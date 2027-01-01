"""The inbox shows what each item answers."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.inbox.context import CONTEXT_KEY, refresh, stored_items
from apps.inbox.models import InboxMessage, InboxReply
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from providers.inbox_context import item


@pytest.fixture
def ig_account(db, inbox_workspace):
    return SocialAccount.objects.create(
        workspace=inbox_workspace,
        platform="instagram",
        account_platform_id="page-9",
        account_name="Our Brand",
        oauth_access_token="tok",
    )


def _message(account, **kwargs):
    defaults = {
        "workspace": account.workspace,
        "social_account": account,
        "platform_message_id": "pm-x",
        "message_type": InboxMessage.MessageType.COMMENT,
        "sender_name": "Ada",
        "body": "hi",
        "received_at": timezone.now() - timedelta(hours=1),
    }
    defaults.update(kwargs)
    return InboxMessage.objects.create(**defaults)


@pytest.mark.django_db
def test_refresh_keeps_the_provider_items(ig_account):
    message = _message(ig_account, extra={"post_id": "m1"})
    post = item("post", "On your post", text="Our caption", link="https://www.instagram.com/p/a/")
    with patch("providers.instagram.InstagramProvider.get_inbox_context", return_value=[post]) as fetch:
        assert refresh(message) == [post]
        assert refresh(message) == [post]  # kept: no second call while fresh
    assert fetch.call_count == 1
    message.refresh_from_db()
    assert stored_items(message) == [post]
    assert message.extra[CONTEXT_KEY]["v"] == 1


@pytest.mark.django_db
def test_stale_context_is_fetched_again(ig_account):
    old = (timezone.now() - timedelta(days=3)).isoformat()
    message = _message(ig_account, extra={"post_id": "m1", CONTEXT_KEY: {"v": 1, "at": old, "items": []}})
    with patch("providers.instagram.InstagramProvider.get_inbox_context", return_value=[]) as fetch:
        refresh(message)
    assert fetch.call_count == 1


@pytest.mark.django_db
def test_a_reply_to_our_own_reply_is_quoted_without_asking_the_platform(ig_account):
    ours = _message(ig_account, platform_message_id="c-1")
    InboxReply.objects.create(
        inbox_message=ours,
        body="Our answer",
        status=InboxReply.Status.SENT,
        platform_reply_id="r-1",
        sent_at=timezone.now(),
    )
    message = _message(ig_account, platform_message_id="c-2", extra={"post_id": "m1", "parent_id": "r-1"})
    with patch("providers.instagram.InstagramProvider.get_inbox_context", return_value=[]) as fetch:
        items = refresh(message)
    assert items[0]["label"] == "In reply to your reply" and items[0]["text"] == "Our answer"
    assert "parent_id" not in fetch.call_args.args[2]


@pytest.mark.django_db
def test_dm_quoting_our_message(ig_account):
    earlier = _message(ig_account, platform_message_id="dm-0", message_type=InboxMessage.MessageType.DM)
    InboxReply.objects.create(
        inbox_message=earlier,
        body="See you then",
        status=InboxReply.Status.SENT,
        platform_reply_id="mid.ours",
        sent_at=timezone.now(),
    )
    message = _message(
        ig_account,
        platform_message_id="dm-1",
        message_type=InboxMessage.MessageType.DM,
        body="",
        extra={"dm_context": {"reply_to": {"mid": "mid.ours"}}},
    )
    with patch("providers.instagram.InstagramProvider.get_inbox_context", return_value=[]):
        items = refresh(message)
    assert items == [item("quoted", "Replying to your message", text="See you then", author="Our Brand")]


@pytest.mark.django_db
def test_caption_falls_back_to_the_composer_when_the_platform_cannot_say(ig_account):
    from apps.composer.models import PlatformPost, Post

    post = Post.objects.create(workspace=ig_account.workspace, caption="Composer caption")
    platform_post = PlatformPost.objects.create(post=post, social_account=ig_account, platform_post_id="m1")
    message = _message(ig_account, extra={"post_id": "m1"}, related_post=platform_post)
    with patch("providers.instagram.InstagramProvider.get_inbox_context", return_value=[]):
        items = refresh(message)
    assert items == [item("post", "On your post", text="Composer caption")]


@pytest.mark.django_db
def test_mention_placeholder_is_replaced_by_the_mention(ig_account):
    message = _message(
        ig_account,
        message_type=InboxMessage.MessageType.MENTION,
        sender_name="Instagram",
        body="You were mentioned on Instagram. Open the post to read the mention.",
        extra={"media_id": "m9"},
    )
    found = item("mention", "Mentioned you in their post", text="Thanks @ourbrand", author="friend")
    with patch("providers.instagram.InstagramProvider.get_inbox_context", return_value=[found]):
        refresh(message)
    message.refresh_from_db()
    assert message.body == "Thanks @ourbrand" and message.sender_name == "friend"


@pytest.mark.django_db
def test_a_provider_error_leaves_the_message_alone(ig_account):
    message = _message(ig_account, extra={"post_id": "m1"})
    with patch("providers.instagram.InstagramProvider.get_inbox_context", side_effect=RuntimeError("x")):
        assert refresh(message) == []


@pytest.mark.django_db
def test_the_message_panel_shows_the_post(client, inbox_workspace, ig_account, user, org_owner):
    WorkspaceMembership.objects.create(
        user=user, workspace=inbox_workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )
    client.force_login(user)
    message = _message(ig_account, extra={"post_id": "m1"})
    post = item(
        "post",
        "On your post",
        text="Swimmingly caption",
        image="https://cdn/p.jpg",
        link="https://www.instagram.com/p/a/",
    )
    with patch("providers.instagram.InstagramProvider.get_inbox_context", return_value=[post]):
        resp = client.get(f"/workspace/{inbox_workspace.id}/inbox/{message.id}/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Swimmingly caption" in body and "https://cdn/p.jpg" in body and 'data-testid="inbox-context"' in body


@pytest.mark.django_db
def test_api_response_carries_the_kept_context(ig_account):
    from apps.api.schemas import InboxMessageResponse

    post = item("post", "On your post", text="Caption")
    message = _message(ig_account, extra={CONTEXT_KEY: {"v": 1, "at": timezone.now().isoformat(), "items": [post]}})
    data = InboxMessageResponse.from_message(message).model_dump()
    assert data["context"] == [post]


@pytest.mark.django_db
def test_new_polled_message_queues_the_lookup(ig_account, django_capture_on_commit_callbacks):
    from apps.inbox.tasks import InboxSyncEngine
    from providers.types import InboxMessage as Incoming

    incoming = Incoming(
        platform_message_id="c-9",
        sender_id="u",
        sender_name="u",
        text="hello",
        timestamp=timezone.now(),
        extra={"post_id": "m1"},
    )
    with patch("apps.inbox.tasks.fill_inbox_context") as task, django_capture_on_commit_callbacks(execute=True):
        InboxSyncEngine()._upsert_message(ig_account, incoming, notify=False)
    task.assert_called_once()


@pytest.mark.django_db
def test_a_dm_bubble_shows_the_shared_post(client, inbox_workspace, ig_account, user, org_owner):
    WorkspaceMembership.objects.create(
        user=user, workspace=inbox_workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )
    client.force_login(user)
    shared = item("share", "Shared a Reel", link="https://www.instagram.com/reel/ABC123/")
    message = _message(
        ig_account,
        message_type=InboxMessage.MessageType.DM,
        body="",
        extra={
            "sender_id": "u1",
            CONTEXT_KEY: {"v": 1, "at": timezone.now().isoformat(), "items": [shared]},
        },
    )
    resp = client.get(f"/workspace/{inbox_workspace.id}/inbox/{message.id}/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Shared a Reel" in body and "https://www.instagram.com/reel/ABC123/" in body
    assert "Open in Instagram" in body
