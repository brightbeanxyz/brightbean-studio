"""Instagram (instagrapi) sessions use polling, not Meta OAuth webhooks."""

from io import StringIO

import pytest
from django.core.management import call_command

from apps.social_accounts.models import SocialAccount
from apps.social_accounts.webhooks import subscribe_account_webhooks
from providers.instagram_session import InstagramSessionProvider


@pytest.fixture
def instagram_account(db, organization):
    from apps.workspaces.models import Workspace

    workspace = Workspace.objects.create(name="Instagram session workspace", organization=organization)
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="instagram_session",
        account_platform_id="ig-1",
        account_name="Instagram",
        oauth_access_token='{"uuids":{}}',
        webhook_target_id="obsolete-page",
        webhook_error="Obsolete Graph webhook warning",
        webhook_needs_reconnect=True,
        missing_scopes=["instagram_manage_messages"],
    )


@pytest.mark.django_db
def test_instagram_diagnostic_reports_session_polling_without_graph_checks(instagram_account):
    output = StringIO()
    call_command(
        "diagnose_instagram_messages",
        account_id=str(instagram_account.id),
        json=True,
        refresh_scopes=True,
        stdout=output,
    )
    report = __import__("json").loads(output.getvalue())
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["Authentication"]["ok"] is True
    assert "session" in checks["Authentication"]["detail"].lower()
    assert checks["Inbox delivery"]["ok"] is True
    assert "poll" in checks["Inbox delivery"]["detail"].lower()
    assert "Page messaging task" not in checks
    assert "DM readability" not in checks
    instagram_account.refresh_from_db()
    assert instagram_account.missing_scopes == []
    assert instagram_account.webhook_needs_reconnect is False


@pytest.mark.django_db
def test_instagram_session_clears_obsolete_webhook_state(instagram_account):
    provider = InstagramSessionProvider()
    assert provider.auth_type.value == "session"
    assert provider.webhooks_supported is False
    assert subscribe_account_webhooks(instagram_account) is False
    instagram_account.refresh_from_db()
    assert instagram_account.webhook_error == ""
    assert instagram_account.webhook_needs_reconnect is False
