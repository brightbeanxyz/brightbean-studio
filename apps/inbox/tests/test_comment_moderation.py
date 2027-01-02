"""Hiding and deleting Instagram comments from the inbox.

Deleting is irreversible on the platform, so most of these pin down when the
call must *not* go out, and that nothing is recorded unless Meta confirmed it.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.utils import timezone

from apps.inbox import services
from apps.inbox.models import InboxMessage, InboxReply
from apps.inbox.tasks import InboxSyncEngine
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from providers.exceptions import APIError, RateLimitError
from providers.threads import ThreadsProvider

pytestmark = pytest.mark.django_db

ROLE = WorkspaceMembership.WorkspaceRole


@pytest.fixture
def account(inbox_workspace):
    return SocialAccount.objects.create(
        workspace=inbox_workspace,
        platform="instagram_login",
        account_platform_id="ig-1",
        account_name="Shop",
        oauth_access_token="tok",
    )


@pytest.fixture
def comment(account):
    return InboxMessage.objects.create(
        workspace=account.workspace,
        social_account=account,
        platform_message_id="17900001",
        message_type=InboxMessage.MessageType.COMMENT,
        sender_name="Ada",
        sender_handle="ada-id",
        body="spam",
        extra={"post_id": "18000001"},
        received_at=timezone.now(),
    )


@pytest.fixture
def provider():
    mock = MagicMock()
    with patch("apps.inbox.services.get_provider", return_value=mock):
        yield mock


@pytest.fixture
def as_role(client, user, inbox_workspace):
    def login(role=ROLE.OWNER):
        WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role=role)
        client.force_login(user)
        return client

    return login


def _url(message, action):
    return f"/workspace/{message.workspace_id}/inbox/{message.id}/comment/{action}/"


def test_hide_then_unhide(as_role, comment, provider):
    client = as_role()

    page = client.post(_url(comment, "hide"), {"hidden": "true"}).content.decode()
    provider.set_comment_hidden.assert_called_with("tok", "17900001", True)
    comment.refresh_from_db()
    assert comment.extra == {"post_id": "18000001", "comment_hidden": True}
    assert "Unhide comment" in page

    client.post(_url(comment, "hide"), {"hidden": "false"})
    provider.set_comment_hidden.assert_called_with("tok", "17900001", False)
    comment.refresh_from_db()
    assert comment.extra["comment_hidden"] is False


def test_hide_rejects_a_missing_value(as_role, comment, provider):
    assert as_role().post(_url(comment, "hide")).status_code == 400
    provider.set_comment_hidden.assert_not_called()


def test_delete_archives_and_records_who_did_it(as_role, user, comment, provider):
    page = as_role().post(_url(comment, "delete")).content.decode()

    provider.delete_comment.assert_called_once_with("tok", "17900001")
    comment.refresh_from_db()
    assert comment.status == InboxMessage.Status.ARCHIVED
    assert comment.extra["comment_deleted_at"]
    assert comment.extra["comment_deleted_by"] == str(user.pk)
    assert comment.body == "spam"
    assert "This comment was deleted" in page
    assert "Delete comment" not in page


def test_delete_asks_for_confirmation(as_role, comment):
    page = as_role().get(f"/workspace/{comment.workspace_id}/inbox/{comment.id}/").content.decode()
    assert "Delete this comment from Instagram? This cannot be undone." in page


def test_a_second_delete_never_reaches_the_platform(comment, provider):
    services.delete_comment(comment)
    with pytest.raises(services.ModerationError):
        services.delete_comment(comment)
    assert provider.delete_comment.call_count == 1


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (APIError("secret trace", status_code=400), "refused"),
        (APIError("secret trace", status_code=502), "did not confirm"),
        (APIError("secret trace"), "did not confirm"),
        (APIError("secret trace", retryable=False), "refused"),
        (httpx.ReadTimeout("secret trace"), "did not confirm"),
        (RateLimitError("secret trace"), "rate limit"),
    ],
)
def test_a_failed_delete_changes_nothing_and_says_why(as_role, comment, provider, exc, expected):
    provider.delete_comment.side_effect = exc
    response = as_role().post(_url(comment, "delete"))

    page = response.content.decode()
    assert response.status_code == 200
    assert expected in page
    assert "secret trace" not in page
    comment.refresh_from_db()
    assert "comment_deleted_at" not in comment.extra
    assert comment.status != InboxMessage.Status.ARCHIVED


@pytest.mark.parametrize("message_type", ["mention", "dm", "review"])
def test_only_comments_can_be_moderated(comment, provider, message_type):
    """A caption mention stores a media id: deleting it would target a post."""
    InboxMessage.objects.filter(pk=comment.pk).update(message_type=message_type)
    with pytest.raises(services.ModerationError):
        services.delete_comment(comment)
    provider.delete_comment.assert_not_called()


def test_other_platforms_have_no_buttons(as_role, inbox_message, provider):
    page = as_role().post(_url(inbox_message, "delete")).content.decode()
    provider.delete_comment.assert_not_called()
    assert "Hide comment" not in page
    assert "Delete comment" not in page


def test_a_provider_opts_in_to_each_action_on_its_own(as_role, comment, provider, monkeypatch):
    """Threads, for one, can hide a reply it cannot delete."""
    monkeypatch.setattr(ThreadsProvider, "set_comment_hidden", lambda *args: None)
    SocialAccount.objects.filter(pk=comment.social_account_id).update(platform="threads")
    provider.set_comment_hidden.side_effect = APIError("secret trace", status_code=400)
    client = as_role()

    page = client.post(_url(comment, "hide"), {"hidden": "true"}).content.decode()
    provider.set_comment_hidden.assert_called_once_with("tok", "17900001", True)
    assert "Threads refused the change." in page
    assert "Instagram" not in page
    assert "Hide comment" in page
    assert "Delete comment" not in page

    client.post(_url(comment, "delete"))
    provider.delete_comment.assert_not_called()


@pytest.mark.parametrize("action", ["hide", "delete"])
def test_a_viewer_is_refused(as_role, comment, provider, action):
    assert as_role(ROLE.VIEWER).post(_url(comment, action), {"hidden": "true"}).status_code == 403
    assert provider.mock_calls == []


def test_a_comment_of_another_workspace_is_not_found(as_role, organization, comment, provider):
    from apps.workspaces.models import Workspace

    client = as_role()
    other = Workspace.objects.create(name="Other", organization=organization)
    InboxMessage.objects.filter(pk=comment.pk).update(workspace=other)
    assert client.post(_url(comment, "delete")).status_code == 404
    assert provider.mock_calls == []


def test_get_does_not_delete(as_role, comment, provider):
    assert as_role().get(_url(comment, "delete")).status_code == 405
    assert provider.mock_calls == []


def test_a_deleted_comment_cannot_be_replied_to(comment, provider):
    services.delete_comment(comment)
    comment.refresh_from_db()
    with pytest.raises(Exception, match="deleted"):
        services.send_reply(message=comment, body="hello")
    provider.reply_to_comment.assert_not_called()
    assert not InboxReply.objects.exists()


def test_a_later_poll_keeps_the_deletion(comment, account, provider):
    services.delete_comment(comment)
    polled = SimpleNamespace(
        platform_message_id="17900001",
        sender_id="ada-id",
        sender_name="Ada",
        text="spam",
        message_type="comment",
        timestamp=timezone.now(),
        extra={"post_id": "18000001"},
    )
    InboxSyncEngine()._upsert_message(account, polled)
    comment.refresh_from_db()
    assert comment.extra["comment_deleted_at"]
    assert comment.status == InboxMessage.Status.ARCHIVED
