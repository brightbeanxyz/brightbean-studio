"""Tests for the connection-link OAuth flow — PKCE round-trip for TikTok.

The connection-link flow is a second, public OAuth entry point (separate from
social_accounts.connect_platform). It must apply PKCE for providers that need
it (TikTok), otherwise the authorize URL lacks code_challenge and TikTok
rejects it with errCode=10007.
"""

from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.onboarding.models import ConnectionLink
from apps.onboarding.views import CONNECTION_LINK_OAUTH_SESSION_KEY, _sign_connection_link_state
from providers.types import AccountProfile, OAuthTokens


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Test WS", organization=organization)


@pytest.fixture
def connection_link(db, workspace):
    return ConnectionLink.objects.create(
        workspace=workspace,
        expires_at=timezone.now() + timezone.timedelta(days=1),
    )


@pytest.mark.django_db
@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("business_login", [False, True])
def test_instagram_connection_link_keeps_meta_oauth(client, connection_link, settings, flag, business_login):
    settings.PLATFORM_INSTAGRAM_FACEBOOK_DM_SCOPES_ENABLED = flag
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        "instagram": {"app_id": "ID", "app_secret": "SECRET", "config_id": "config-1"}
        if business_login
        else {"app_id": "ID", "app_secret": "SECRET"}
    }
    provider = MagicMock()
    provider.get_auth_url.return_value = "https://www.facebook.com/dialog/oauth?client_id=ID"
    url = reverse("onboarding:connection_oauth_start", kwargs={"token": connection_link.token})
    with patch("apps.onboarding.views._get_provider_for_platform", return_value=provider):
        response = client.post(url, {"platform": "instagram"})

    assert response.status_code == 302
    assert response.url.startswith("https://www.facebook.com/dialog/oauth")
    provider.get_auth_url.assert_called_once()
    assert client.session[CONNECTION_LINK_OAUTH_SESSION_KEY]["platform"] == "instagram"


@pytest.mark.django_db
def test_instagram_session_connection_link_uses_instagram_session_form(client, connection_link):
    url = reverse("onboarding:connection_oauth_start", kwargs={"token": connection_link.token})
    response = client.post(url, {"platform": "instagram_session"})
    assert response.status_code == 302
    assert response.url == reverse("onboarding:connection_instagram", kwargs={"token": connection_link.token})
    assert CONNECTION_LINK_OAUTH_SESSION_KEY not in client.session


@pytest.mark.django_db
def test_instagram_connection_link_renders_credential_form(client, connection_link):
    url = reverse("onboarding:connection_instagram", kwargs={"token": connection_link.token})
    response = client.get(url)
    assert response.status_code == 200
    assert b'name="username"' in response.content
    assert b'name="password"' in response.content
    assert b'name="verification_code"' in response.content
    submit_url = reverse("onboarding:connection_instagram_submit", kwargs={"token": connection_link.token})
    assert submit_url.encode() in response.content


@pytest.mark.django_db
def test_instagram_connection_link_form_stores_session_and_usage(client, connection_link):
    from unittest.mock import MagicMock

    from apps.onboarding.models import ConnectionLinkUsage
    from apps.social_accounts.models import SocialAccount
    from providers.types import AccountProfile, OAuthTokens

    tokens = OAuthTokens(access_token='{"uuids": "session"}', refresh_token="", token_type="Session")
    provider = MagicMock()
    provider.create_session.return_value = tokens
    provider.get_profile.return_value = AccountProfile(platform_id="ig-42", name="Bean", handle="brightbean")
    account = SocialAccount.objects.create(
        workspace=connection_link.workspace,
        platform="instagram_session",
        account_platform_id="ig-42",
        account_name="Bean",
        oauth_access_token=tokens.access_token,
    )
    url = reverse("onboarding:connection_instagram_submit", kwargs={"token": connection_link.token})
    with (
        patch("apps.onboarding.views._get_provider_for_platform", return_value=provider),
        patch("apps.onboarding.views._create_or_update_account", return_value=account) as save_account,
    ):
        response = client.post(url, {"username": "brightbean", "password": "private"})

    assert response.status_code == 302
    assert response.url == reverse("onboarding:connection_page", kwargs={"token": connection_link.token})
    provider.create_session.assert_called_once_with("brightbean", "private", verification_code="")
    save_account.assert_called_once()
    assert save_account.call_args.kwargs["platform"] == "instagram_session"
    assert save_account.call_args.kwargs["access_token"] == tokens.access_token
    assert ConnectionLinkUsage.objects.filter(connection_link=connection_link, social_account=account).exists()


@pytest.mark.django_db
def test_instagram_connection_link_does_not_echo_login_error_or_password(client, connection_link):
    from unittest.mock import MagicMock

    provider = MagicMock()
    provider.create_session.side_effect = RuntimeError("private password leaked")
    url = reverse("onboarding:connection_instagram_submit", kwargs={"token": connection_link.token})
    with patch("apps.onboarding.views._get_provider_for_platform", return_value=provider):
        response = client.post(url, {"username": "brightbean", "password": "private"})

    assert response.status_code == 302
    assert b"private password" not in response.content
    assert (
        client.session["connection_link_error"]
        == "Failed to connect Instagram account. Check the credentials and 2FA code."
    )


@pytest.mark.django_db
class TestConnectionLinkPkce:
    def test_oauth_start_generates_and_forwards_verifier(self, client, workspace, connection_link):
        from apps.credentials.models import PlatformCredential

        PlatformCredential.objects.create(
            organization=workspace.organization,
            platform="tiktok",
            credentials={"client_key": "k", "client_secret": "s"},
            is_configured=True,
        )

        mock_provider = MagicMock()
        mock_provider.uses_pkce = True
        mock_provider.get_auth_url.return_value = "https://www.tiktok.com/v2/auth/authorize/?ok=1"

        url = reverse("onboarding:connection_oauth_start", kwargs={"token": connection_link.token})
        with patch("apps.onboarding.views._get_provider_for_platform", return_value=mock_provider):
            response = client.post(url, {"platform": "tiktok"})

        assert response.status_code == 302
        verifier = client.session[CONNECTION_LINK_OAUTH_SESSION_KEY]["code_verifier"]
        assert verifier  # non-empty
        _, kwargs = mock_provider.get_auth_url.call_args
        assert kwargs["code_verifier"] == verifier

    def test_oauth_callback_replays_verifier(self, client, workspace, connection_link):
        nonce = "nonce-xyz"
        verifier = "stored-connection-verifier"
        state = _sign_connection_link_state(workspace.id, "tiktok", connection_link.token, nonce)
        session = client.session
        session[CONNECTION_LINK_OAUTH_SESSION_KEY] = {
            "nonce": nonce,
            "workspace_id": str(workspace.id),
            "platform": "tiktok",
            "token": connection_link.token,
            "code_verifier": verifier,
        }
        session.save()

        mock_provider = MagicMock()
        mock_provider.exchange_code.return_value = OAuthTokens(access_token="tok", refresh_token="r", expires_in=3600)
        mock_provider.get_profile.return_value = AccountProfile(platform_id="open-1", name="TT")

        url = reverse("onboarding:oauth_callback", kwargs={"platform": "social1"})
        with patch("apps.onboarding.views._get_provider_for_platform", return_value=mock_provider):
            response = client.get(url, {"code": "auth-code", "state": state})

        assert response.status_code == 302
        mock_provider.exchange_code.assert_called_once()
        _, kwargs = mock_provider.exchange_code.call_args
        assert kwargs["code_verifier"] == verifier


@pytest.mark.django_db
class TestConnectionLinkPageTokens:
    """A Page must be driven by its own token, and a Page we had to skip must
    not leave the client on a success page for an account never connected."""

    def _callback(self, client, workspace, connection_link, pages):
        nonce = "nonce-pages"
        state = _sign_connection_link_state(workspace.id, "facebook", connection_link.token, nonce)
        session = client.session
        session[CONNECTION_LINK_OAUTH_SESSION_KEY] = {
            "nonce": nonce,
            "workspace_id": str(workspace.id),
            "platform": "facebook",
            "token": connection_link.token,
        }
        session.save()

        provider = MagicMock()
        provider.exchange_code.return_value = OAuthTokens(access_token="USER-TOKEN", refresh_token="", expires_in=None)
        provider.get_profile.return_value = AccountProfile(platform_id="me-1", name="Owner")
        provider.get_user_pages.return_value = pages

        url = reverse("onboarding:oauth_callback", kwargs={"platform": "facebook"})
        with (
            patch("apps.onboarding.views._get_provider_for_platform", return_value=provider),
            patch("apps.social_accounts.views.subscribe_account_webhooks_task"),
        ):
            response = client.get(url, {"code": "auth-code", "state": state})
        return response

    def test_a_page_is_connected_with_its_own_token(self, client, workspace, connection_link):
        from apps.social_accounts.models import SocialAccount

        response = self._callback(
            client,
            workspace,
            connection_link,
            [{"id": "page-1", "name": "Page One", "access_token": "PAGE-TOKEN"}],
        )

        assert response.status_code == 302
        account = SocialAccount.objects.get(account_platform_id="page-1")
        assert account.oauth_access_token == "PAGE-TOKEN"
        assert "connection_link_error" not in client.session

    def test_a_page_without_its_own_token_is_reported_not_silently_dropped(self, client, workspace, connection_link):
        from apps.social_accounts.models import SocialAccount

        response = self._callback(
            client,
            workspace,
            connection_link,
            [
                {"id": "page-1", "name": "Page One", "access_token": "PAGE-TOKEN"},
                {"id": "page-2", "name": "Page Two"},
            ],
        )

        assert response.status_code == 302
        assert SocialAccount.objects.filter(account_platform_id="page-1").exists()
        # Never connected with the user token as a stand-in.
        assert not SocialAccount.objects.filter(account_platform_id="page-2").exists()
        error = client.session["connection_link_error"]
        assert "Page Two" in error
        assert "Page One" not in error
