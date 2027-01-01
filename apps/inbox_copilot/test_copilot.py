import json
from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.template.loader import get_template
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox.models import InboxMessage, InboxReply
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

from .models import Profile, Suggestion
from .provider import generate
from .services import context, eligible
from .tasks import discover, process
from .views import preferences, suggestion


@pytest.fixture
def setup(user, organization, settings):
    settings.ENCRYPTION_KEY_SALT = "test-only"
    ws = Workspace.objects.create(organization=organization, name="Example")
    member = WorkspaceMembership.objects.create(workspace=ws, user=user, workspace_role="owner")
    account = SocialAccount.objects.create(
        workspace=ws, account_name="Studio", platform="instagram", account_platform_id="123"
    )
    p = Profile.objects.create(member=member, secret="test-credential", automatic=True)
    p.accounts.add(account)
    message = InboxMessage.objects.create(
        workspace=ws,
        social_account=account,
        sender_name="Reader",
        body="Thanks!",
        received_at=timezone.now(),
        platform_message_id="456",
        message_type="comment",
    )
    return p, message


def post(rf, member, **values):
    request = rf.post("/", values)
    request.user = member.user
    request.workspace_membership = member
    return request


def test_private_queue(setup, rf):
    p, msg = setup
    other = User.objects.create_user(email="other@example.com", name="Other", tos_accepted_at=timezone.now())
    member = WorkspaceMembership.objects.create(workspace=msg.workspace, user=other, workspace_role="manager")
    second = Profile.objects.create(member=member, secret="different")
    second.accounts.add(msg.social_account)
    discover(p, timezone.now())
    discover(p, timezone.now())
    job = Suggestion.objects.get()
    with patch("apps.inbox_copilot.tasks.generate", return_value=("ready", "Private suggestion")) as call:
        process(job.pk, p.pk)
        process(job.pk, p.pk)
        call.assert_called_once()
        assert call.call_args.args[0] == p.secret
    assert not msg.replies.exists()
    response = suggestion(post(rf, member), msg.workspace_id, msg.pk)
    assert json.loads(response.content) == {"state": "idle"}
    assert b"Private suggestion" in suggestion(post(rf, p.member), msg.workspace_id, msg.pk).content
    msg.body = "Edited"
    msg.save()
    assert b"Private suggestion" not in suggestion(post(rf, p.member), msg.workspace_id, msg.pk).content


def test_encryption_and_removal(setup, rf):
    p, msg = setup
    with connection.cursor() as cursor:
        cursor.execute("SELECT secret FROM inbox_copilot_profile WHERE id = %s", [p.pk])
        assert cursor.fetchone()[0] != p.secret
    assert Profile.objects.get(pk=p.pk).secret == p.secret
    discover(p, timezone.now())
    preferences(post(rf, p.member, action="remove"), msg.workspace_id)
    assert not Profile.objects.exists()
    assert not Suggestion.objects.exists()


def test_disabled_and_ineligible(setup, rf):
    p, msg = setup
    assert eligible(p, msg)
    for field, value in [
        ("message_type", "dm"),
        ("status", "archived"),
        ("sender_name", "Studio"),
        ("sentiment", "negative"),
    ]:
        original = getattr(msg, field)
        setattr(msg, field, value)
        assert not eligible(p, msg)
        setattr(msg, field, original)
    p.accounts.clear()
    assert not eligible(p, msg)
    p.member.workspace_role = "viewer"
    with pytest.raises(PermissionDenied):
        suggestion(post(rf, p.member), msg.workspace_id, msg.pk)


def test_examples(setup):
    p, msg = setup
    for kind, status, body in [("comment", "sent", "Hello!"), ("dm", "sent", "Private"), ("comment", "draft", "Draft")]:
        source = InboxMessage.objects.create(
            workspace=msg.workspace,
            social_account=msg.social_account,
            sender_name="Reader",
            platform_message_id=body,
            message_type=kind,
            received_at=timezone.now(),
        )
        InboxReply.objects.create(
            inbox_message=source, author=p.member.user, status=status, body=body, sent_at=timezone.now()
        )
    assert context(p, msg)["examples"] == ["Hello!"]


def test_cap(setup, rf):
    p, msg = setup
    p.day, p.used = timezone.now().date(), p.daily_limit
    p.save()
    response = suggestion(post(rf, p.member, action="draft"), msg.workspace_id, msg.pk)
    assert json.loads(response.content)["state"] == "limit"
    assert not Suggestion.objects.exists()


@pytest.mark.parametrize("code,state", [("insufficient_quota", "quota"), ("rate_limit_exceeded", "throttled")])
def test_provider_errors(code, state):
    response = Mock(status_code=429)
    response.json.return_value = {"error": {"code": code, "message": "never echo this"}}
    with patch("apps.inbox_copilot.provider.httpx.post", return_value=response):
        assert generate("dummy", {}) == (state, "")


def test_templates():
    for name in ("settings", "widget"):
        get_template(f"inbox_copilot/{name}.html")
