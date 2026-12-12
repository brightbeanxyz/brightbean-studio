"""Tests for social_accounts views."""

import re
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.core import signing
from django.db import connection
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.social_accounts.models import SocialAccount
from apps.social_accounts.views import (
    OAUTH_SESSION_KEY,
    _sign_state,
    _unsign_state,
    promote_meta_user_token,
)
from providers.exceptions import InstagramLoginError, OAuthError
from providers.types import AccountProfile, OAuthTokens


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Test WS", organization=organization)


@pytest.fixture
def manager_setup(db, user, organization, workspace):
    """Set up user as org owner + workspace manager."""
    from apps.members.models import OrgMembership, WorkspaceMembership

    OrgMembership.objects.create(user=user, organization=organization, org_role="owner")
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="manager")
    return user


@pytest.fixture
def authenticated_client(client, user, manager_setup):
    client.force_login(user)
    return client


class TestInstagramSessionConnectView:
    @pytest.mark.django_db
    def test_login_form_requires_authenticated_manager(self, client, workspace):
        url = reverse("social_accounts:connect_instagram", kwargs={"workspace_id": workspace.id})
        response = client.get(url)
        assert response.status_code == 302

    @pytest.mark.django_db
    def test_invalid_credentials_are_not_echoed(self, authenticated_client, workspace):
        url = reverse("social_accounts:connect_instagram", kwargs={"workspace_id": workspace.id})
        response = authenticated_client.post(url, {"username": "", "password": "dont-echo"})
        assert response.status_code == 200
        assert b"dont-echo" not in response.content

    @pytest.mark.django_db
    @patch("apps.social_accounts.views._create_or_update_account")
    @patch("apps.social_accounts.views._get_provider_for_platform")
    def test_session_connect_persists_authenticated_profile(
        self, get_provider, save_account, authenticated_client, workspace
    ):
        provider = MagicMock()
        provider.create_session.return_value = OAuthTokens(access_token='{"session": true}', token_type="Session")
        provider.get_profile.return_value = AccountProfile(
            platform_id="ig-123", name="Test Account", handle="test_account"
        )
        get_provider.return_value = provider
        url = reverse("social_accounts:connect_instagram", kwargs={"workspace_id": workspace.id})
        response = authenticated_client.post(
            url, {"username": "@test_account", "password": " secret ", "verification_code": "123456"}
        )
        assert response.status_code == 302
        provider.create_session.assert_called_once_with("test_account", " secret ", verification_code="123456")
        save_account.assert_called_once()
        assert save_account.call_args.kwargs["platform"] == "instagram_session"
        assert save_account.call_args.kwargs["access_token"] == '{"session": true}'
        assert b"secret" not in response.content

    @pytest.mark.django_db
    @patch("apps.social_accounts.views._get_provider_for_platform")
    def test_instagram_login_error_shows_actionable_safe_message(self, get_provider, authenticated_client, workspace):
        provider = MagicMock()
        provider.create_session.side_effect = InstagramLoginError(
            "IG_CREDENTIALS_REJECTED",
            "Instagram rejected these credentials. Check the username and password.",
        )
        get_provider.return_value = provider
        url = reverse("social_accounts:connect_instagram", kwargs={"workspace_id": workspace.id})

        response = authenticated_client.post(
            url,
            {"username": "test_account", "password": "never-show-this", "verification_code": ""},
        )

        assert response.status_code == 200
        assert b"Instagram rejected these credentials" in response.content
        assert b"never-show-this" not in response.content
        assert b"Failed to connect Instagram account" not in response.content

    @pytest.mark.django_db
    @patch("apps.social_accounts.views._get_provider_for_platform")
    def test_session_connect_end_to_end_persists_only_encrypted_session(
        self, get_provider, authenticated_client, workspace
    ):
        password = "do-not-store-this-password"
        session_token = '{"sessionid":"instagram-session-cookie"}'
        provider = MagicMock()
        provider.create_session.return_value = OAuthTokens(access_token=session_token, token_type="Session")
        provider.get_profile.return_value = AccountProfile(
            platform_id="ig-e2e", name="E2E Account", handle="e2e_account"
        )
        get_provider.return_value = provider
        url = reverse("social_accounts:connect_instagram", kwargs={"workspace_id": workspace.id})

        response = authenticated_client.post(
            url,
            {"username": "@e2e_account", "password": password, "verification_code": "123456"},
        )

        assert response.status_code == 302
        provider.create_session.assert_called_once_with("e2e_account", password, verification_code="123456")
        account = SocialAccount.objects.get(
            workspace=workspace, platform="instagram_session", account_platform_id="ig-e2e"
        )
        assert account.account_handle == "e2e_account"
        assert account.oauth_access_token == session_token
        assert account.connection_status == SocialAccount.ConnectionStatus.CONNECTED
        assert password.encode() not in response.content

        with connection.cursor() as cursor:
            table = connection.ops.quote_name(SocialAccount._meta.db_table)
            cursor.execute(
                f"SELECT oauth_access_token FROM {table} WHERE id = %s",
                [account.pk if connection.features.has_native_uuid_field else account.pk.hex],
            )
            stored_token = cursor.fetchone()[0]
        assert stored_token != session_token
        assert password not in str(stored_token)


class TestOAuthState:
    """Test OAuth state parameter signing and validation."""

    def test_sign_and_unsign_state(self):
        state = _sign_state("ws-123", "facebook", "user-456", "nonce-789")
        data = _unsign_state(state)
        assert data["workspace_id"] == "ws-123"
        assert data["platform"] == "facebook"
        assert data["user_id"] == "user-456"
        assert data["nonce"] == "nonce-789"

    def test_expired_state_raises(self):
        state = _sign_state("ws-123", "facebook", "user-456", "nonce")
        with pytest.raises(signing.BadSignature):
            signing.loads(state, salt="social-oauth-state", max_age=0)

    def test_tampered_state_raises(self):
        state = _sign_state("ws-123", "facebook", "user-456", "nonce")
        with pytest.raises(signing.BadSignature):
            _unsign_state(state + "tampered")


@pytest.mark.django_db
class TestAccountListView:
    @pytest.mark.parametrize("flag", [False, True])
    @pytest.mark.parametrize(
        "error",
        [
            "DM notifications require messaging permissions and Page messaging access. Reconnect Instagram.",
            "DM notifications failed. Check messaging permissions and reconnect Instagram.",
            "Comment notifications are connected. Reconnect Instagram to enable DM notifications on its linked Page.",
        ],
    )
    def test_saved_dm_warning_tracks_current_scope_flag(self, authenticated_client, workspace, settings, flag, error):
        settings.PLATFORM_INSTAGRAM_FACEBOOK_DM_SCOPES_ENABLED = flag
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="instagram",
            account_platform_id="ig-1",
            account_name="Instagram",
            missing_scopes=["instagram_manage_messages"],
            messaging_access=False,
            webhooks_active=False,
            webhook_error=error,
            webhook_needs_reconnect=True,
        )
        response = authenticated_client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))
        body = response.content.decode()
        assert ("Contact your administrator to enable it." in body) is not flag
        assert ("Some real-time inbox updates are unavailable" in body) is flag
        assert ("Reconnect" in body) is flag
        # Rendering applies the current policy without modifying retained state.
        account.refresh_from_db()
        assert account.webhook_error == error
        assert account.webhook_needs_reconnect is True

    @pytest.mark.parametrize(
        ("remaining_error", "missing_scopes", "needs_reconnect"),
        [
            (
                "Comment/mention notifications failed. Reconnect Instagram to restore comment permissions.",
                ["instagram_manage_messages"],
                True,
            ),
            ("Comment/mention notifications failed. Try again.", ["instagram_manage_messages"], False),
            (
                "DM notifications require Page metadata permissions. Reconnect Instagram.",
                ["instagram_manage_messages", "pages_manage_metadata"],
                True,
            ),
            ("An unrecognised subscription failure.", ["instagram_manage_messages"], True),
        ],
    )
    def test_disabling_dm_scopes_preserves_other_webhook_warnings(
        self, authenticated_client, workspace, settings, remaining_error, missing_scopes, needs_reconnect
    ):
        settings.PLATFORM_INSTAGRAM_FACEBOOK_DM_SCOPES_ENABLED = False
        dm_error = "DM notifications require messaging permissions and Page messaging access. Reconnect Instagram."
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="instagram",
            account_platform_id="ig-1",
            account_name="Instagram",
            missing_scopes=missing_scopes,
            webhooks_active=False,
            webhook_error=f"{remaining_error} {dm_error}",
            webhook_needs_reconnect=True,
        )
        response = authenticated_client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))
        body = response.content.decode()
        assert remaining_error in body
        assert "Some real-time inbox updates are unavailable" in body
        assert ("Reconnect" in body) is needs_reconnect
        assert ("Try again" in body) is not needs_reconnect
        if "pages_manage_metadata" not in missing_scopes:
            assert dm_error not in body
        assert account.webhook_warning.needs_reconnect is needs_reconnect

    def test_saved_dm_warning_does_not_hide_missing_metadata(self, authenticated_client, workspace, settings):
        settings.PLATFORM_INSTAGRAM_FACEBOOK_DM_SCOPES_ENABLED = False
        SocialAccount.objects.create(
            workspace=workspace,
            platform="instagram",
            account_platform_id="ig-1",
            account_name="Instagram",
            missing_scopes=["instagram_manage_messages", "pages_manage_metadata"],
            webhooks_active=False,
            webhook_error="DM notifications require messaging permissions and Page messaging access. Reconnect Instagram.",
            webhook_needs_reconnect=True,
        )
        response = authenticated_client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))
        body = response.content.decode()
        assert "pages_manage_metadata" in body
        assert "Some real-time inbox updates are unavailable" in body
        assert "Reconnect" in body

    @pytest.mark.parametrize("flag", [False, True])
    def test_intentionally_omitted_dm_permission_does_not_prompt_reconnect(
        self, authenticated_client, workspace, settings, flag
    ):
        settings.PLATFORM_INSTAGRAM_FACEBOOK_DM_SCOPES_ENABLED = flag
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="instagram",
            account_platform_id="ig-1",
            account_name="Instagram",
            missing_scopes=["instagram_manage_messages", "pages_manage_metadata"],
            messaging_access=False,
        )
        response = authenticated_client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))
        assert response.status_code == 200
        assert account.missing_scopes == ["instagram_manage_messages", "pages_manage_metadata"]
        assert "pages_manage_metadata" in account.connection_missing_scopes
        assert ("instagram_manage_messages" in account.connection_missing_scopes) is flag
        body = response.content.decode()
        assert ("Contact your administrator to enable it." in body) is not flag
        assert ("grant messaging access on the linked Facebook Page, then reconnect" in body) is flag

    def test_requires_authentication(self, client, workspace):
        url = reverse("social_accounts:list", kwargs={"workspace_id": workspace.id})
        response = client.get(url)
        assert response.status_code == 302
        assert "/accounts/" in response.url

    def test_returns_200_for_authenticated_user(self, authenticated_client, workspace):
        url = reverse("social_accounts:list", kwargs={"workspace_id": workspace.id})
        response = authenticated_client.get(url)
        assert response.status_code == 200

    def test_shows_connected_accounts(self, authenticated_client, workspace):
        SocialAccount.objects.create(
            workspace=workspace,
            platform="facebook",
            account_platform_id="123",
            account_name="My Facebook Page",
        )
        url = reverse("social_accounts:list", kwargs={"workspace_id": workspace.id})
        response = authenticated_client.get(url)
        assert b"My Facebook Page" in response.content

    def test_shows_empty_state(self, authenticated_client, workspace):
        url = reverse("social_accounts:list", kwargs={"workspace_id": workspace.id})
        response = authenticated_client.get(url)
        assert b"No accounts connected yet" in response.content


@pytest.mark.django_db
class TestConnectPlatformView:
    @pytest.mark.parametrize("entrypoint", ["connect", "reconnect"])
    def test_instagram_session_flow_uses_credentials_form(self, authenticated_client, workspace, entrypoint):
        if entrypoint == "connect":
            url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})
            response = authenticated_client.post(url, {"platform": "instagram_session"})
        else:
            account = SocialAccount.objects.create(
                workspace=workspace,
                platform="instagram_session",
                account_platform_id="ig-1",
                account_name="Instagram Session",
            )
            url = reverse("social_accounts:reconnect", kwargs={"workspace_id": workspace.id, "account_id": account.id})
            response = authenticated_client.post(url)
        assert response.status_code == 302
        assert response.url == reverse("social_accounts:connect_instagram", kwargs={"workspace_id": workspace.id})

    @pytest.mark.parametrize("entrypoint", ["connect", "reconnect"])
    def test_meta_instagram_flow_keeps_oauth(self, authenticated_client, workspace, settings, entrypoint):
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {"instagram": {"app_id": "meta-app", "app_secret": "meta-secret"}}
        provider = MagicMock()
        provider.get_auth_url.return_value = "https://www.facebook.com/dialog/oauth?client_id=meta-app"
        with (
            patch("apps.social_accounts.views._get_provider_for_platform", return_value=provider),
            patch("apps.social_accounts.views.apply_analytics_scope_flag"),
        ):
            if entrypoint == "connect":
                url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})
                response = authenticated_client.post(url, {"platform": "instagram"})
            else:
                account = SocialAccount.objects.create(
                    workspace=workspace,
                    platform="instagram",
                    account_platform_id="ig-meta-1",
                    account_name="Meta Instagram",
                )
                url = reverse(
                    "social_accounts:reconnect",
                    kwargs={"workspace_id": workspace.id, "account_id": account.id},
                )
                response = authenticated_client.post(url)

        assert response.status_code == 302
        assert response.url.startswith("https://www.facebook.com/dialog/oauth")
        provider.get_auth_url.assert_called_once()
        assert authenticated_client.session[OAUTH_SESSION_KEY]["platform"] == "instagram"

    def test_get_shows_meta_and_instagrapi_as_separate_platform_choices(
        self, authenticated_client, workspace, settings
    ):
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {"instagram": {"app_id": "meta-app", "app_secret": "meta-secret"}}
        url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})
        response = authenticated_client.get(url)
        assert response.status_code == 200
        assert b"Connect a Platform" in response.content
        assert b"Instagram (instagrapi)" in response.content
        assert b'value="instagram"' in response.content
        assert b'value="instagram_session"' in response.content

    def test_post_invalid_platform(self, authenticated_client, workspace):
        url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})
        response = authenticated_client.post(url, {"platform": "twitter"})
        assert response.status_code == 302

    def test_post_bluesky_redirects_to_form(self, authenticated_client, workspace):
        from apps.credentials.models import PlatformCredential

        PlatformCredential.objects.create(
            organization=workspace.organization,
            platform="bluesky",
            credentials={"handle": "test"},
            is_configured=True,
        )
        url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})
        response = authenticated_client.post(url, {"platform": "bluesky"})
        assert response.status_code == 302
        assert "bluesky" in response.url

    def test_pkce_connect_generates_and_forwards_verifier(self, authenticated_client, workspace):
        """A PKCE provider (TikTok) gets a code_verifier stashed in the session
        and forwarded to get_auth_url so it can derive the code_challenge."""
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

        url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})
        with patch("apps.social_accounts.views._get_provider_for_platform", return_value=mock_provider):
            response = authenticated_client.post(url, {"platform": "tiktok"})

        assert response.status_code == 302
        assert response.url == "https://www.tiktok.com/v2/auth/authorize/?ok=1"

        verifier = authenticated_client.session[OAUTH_SESSION_KEY]["code_verifier"]
        assert verifier  # non-empty
        _, kwargs = mock_provider.get_auth_url.call_args
        assert kwargs["code_verifier"] == verifier

    @override_settings(
        PLATFORM_CREDENTIALS_FROM_ENV={
            "facebook": {"app_id": "FB_ID", "app_secret": "FB_SECRET"},
            "threads": {"app_id": "", "app_secret": ""},
        }
    )
    def test_threads_not_offered_on_meta_credentials_alone(self, authenticated_client, workspace):
        """Threads authorizes against its own App ID, never the Facebook one.

        With only Meta credentials set, offering a Connect button would dead-end
        at Meta's error 4476002, so the platform must read as unconfigured.
        """
        url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})

        # The grid renders Threads as "Not Configured" while Facebook stays live.
        grid = authenticated_client.get(url)
        assert "threads" not in grid.context["configured_platforms"]
        assert "facebook" in grid.context["configured_platforms"]

        response = authenticated_client.post(url, {"platform": "threads"})
        assert response.status_code == 302
        assert response.url == url  # bounced back to the grid, not off to Meta

    @override_settings(PLATFORM_CREDENTIALS_FROM_ENV={"threads": {"app_id": "TH_ID", "app_secret": "TH_SECRET"}})
    def test_threads_connect_uses_threads_app_id(self, authenticated_client, workspace):
        url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})
        response = authenticated_client.post(url, {"platform": "threads"})
        assert response.status_code == 302
        assert response.url.startswith("https://www.threads.com/oauth/authorize?")
        assert "client_id=TH_ID" in response.url

    @override_settings(PLATFORM_CREDENTIALS_FROM_ENV={"threads": {"app_id": "TH_ID", "app_secret": ""}})
    def test_half_configured_platform_is_not_offered(self, authenticated_client, workspace):
        """An app id without its secret must not render a Connect button.

        The credential resolver requires both keys, so offering the button would
        walk the user through the platform's consent screen only to fail at token
        exchange with a generic "Failed to connect account".
        """
        url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})

        grid = authenticated_client.get(url)
        assert "threads" not in grid.context["configured_platforms"]

        response = authenticated_client.post(url, {"platform": "threads"})
        assert response.status_code == 302
        assert response.url == url

    def test_non_pkce_connect_omits_verifier(self, authenticated_client, workspace):
        """A non-PKCE provider stores code_verifier=None and is called without it."""
        from apps.credentials.models import PlatformCredential

        PlatformCredential.objects.create(
            organization=workspace.organization,
            platform="facebook",
            credentials={"client_id": "i", "client_secret": "s"},
            is_configured=True,
        )

        mock_provider = MagicMock()
        mock_provider.uses_pkce = False
        mock_provider.get_auth_url.return_value = "https://facebook.example/auth"

        url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})
        with patch("apps.social_accounts.views._get_provider_for_platform", return_value=mock_provider):
            response = authenticated_client.post(url, {"platform": "facebook"})

        assert response.status_code == 302
        assert authenticated_client.session[OAUTH_SESSION_KEY]["code_verifier"] is None
        _, kwargs = mock_provider.get_auth_url.call_args
        assert "code_verifier" not in kwargs


@pytest.mark.django_db
class TestReconnectView:
    def test_pkce_reconnect_generates_and_forwards_verifier(self, authenticated_client, workspace):
        """Reconnecting a TikTok account must regenerate + forward a PKCE verifier;
        reconnect previously sent no code_challenge -> TikTok errCode 10007."""
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="tiktok",
            account_platform_id="open-1",
            account_name="My TikTok",
        )

        mock_provider = MagicMock()
        mock_provider.uses_pkce = True
        mock_provider.get_auth_url.return_value = "https://www.tiktok.com/v2/auth/authorize/?ok=1"

        url = reverse(
            "social_accounts:reconnect",
            kwargs={"workspace_id": workspace.id, "account_id": account.id},
        )
        with patch("apps.social_accounts.views._get_provider_for_platform", return_value=mock_provider):
            response = authenticated_client.post(url)

        assert response.status_code == 302
        verifier = authenticated_client.session[OAUTH_SESSION_KEY]["code_verifier"]
        assert verifier  # non-empty
        _, kwargs = mock_provider.get_auth_url.call_args
        assert kwargs["code_verifier"] == verifier


@pytest.mark.django_db
class TestOAuthCallbackView:
    def test_error_parameter_shows_message(self, authenticated_client):
        url = reverse("social_accounts:oauth_callback", kwargs={"platform": "facebook"})
        response = authenticated_client.get(url, {"error": "access_denied", "error_description": "User denied"})
        assert response.status_code == 302

    def test_missing_code_shows_error(self, authenticated_client):
        url = reverse("social_accounts:oauth_callback", kwargs={"platform": "facebook"})
        response = authenticated_client.get(url, {"state": "somestate"})
        assert response.status_code == 302

    def test_invalid_state_shows_error(self, authenticated_client):
        url = reverse("social_accounts:oauth_callback", kwargs={"platform": "facebook"})
        response = authenticated_client.get(url, {"code": "abc123", "state": "invalid_state"})
        assert response.status_code == 302

    def test_a_spent_quota_names_the_hour_instead_of_saying_try_again(self, authenticated_client, workspace, user):
        """The reported symptom: "Failed connect..." at 03:00, working at 08:00.

        A YouTube connect calls channels.list, which costs a Data API unit. With
        the day's budget spent, that 403s until midnight US/Pacific — so the
        blanket "Please try again" the callback used to show was advice that
        could not work, and the user kept retrying into a wall for hours.
        """
        from django.contrib.messages import get_messages

        from providers.exceptions import QuotaExceededError

        resets_at = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=5)
        nonce = "nonce-quota"
        state = _sign_state(workspace.id, "youtube", user.id, nonce)
        session = authenticated_client.session
        session[OAUTH_SESSION_KEY] = {"nonce": nonce}
        session.save()

        provider = MagicMock()
        provider.exchange_code.return_value = OAuthTokens(access_token="tok", refresh_token="r", expires_in=3600)
        provider.get_profile.side_effect = QuotaExceededError(
            "YouTube daily quota exhausted (data API)",
            status_code=403,
            resets_at=resets_at,
            quota_scope="data",
            platform="YouTube",
        )

        url = reverse("social_accounts:oauth_callback", kwargs={"platform": "youtube"})
        with patch("apps.social_accounts.views._get_provider_for_platform", return_value=provider):
            response = authenticated_client.get(url, {"code": "abc123", "state": state})

        assert response.status_code == 302
        shown = [str(m) for m in get_messages(response.wsgi_request)]
        assert any(f"Try again after {resets_at:%H:%M} UTC" in m for m in shown), shown
        assert not any("Please try again." in m for m in shown), shown
        # Nothing was connected, so the card must not appear half-made.
        assert not SocialAccount.objects.filter(workspace=workspace, platform="youtube").exists()

    def test_threads_callback_persists_a_refresh_credential(self, authenticated_client, workspace, user):
        """A Threads connect must leave the account refreshable.

        Threads returns no separate refresh token, so the provider hands back the
        long-lived access token as one. Runs the real provider with only the HTTP
        layer stubbed: if any link in that chain drops it, the account stores an
        empty oauth_refresh_token, every refresh gate skips it, and the 60-day
        token lapses silently — the original bug.
        """
        from providers.threads import ThreadsProvider

        nonce = "nonce-threads"
        state = _sign_state(workspace.id, "threads", user.id, nonce)
        session = authenticated_client.session
        session[OAUTH_SESSION_KEY] = {"nonce": nonce}
        session.save()

        responses = {
            "oauth/access_token": {"access_token": "short-lived", "user_id": "th-1"},
            "/access_token": {"access_token": "long-lived", "expires_in": 5184000},
            "/me": {"id": "th-1", "username": "tester", "name": "Tester"},
        }

        def _stub(method, url, **kwargs):
            for fragment, body in responses.items():
                if url.endswith(fragment):
                    return MagicMock(json=MagicMock(return_value=body))
            raise AssertionError(f"unexpected Threads request: {url}")

        url = reverse("social_accounts:oauth_callback", kwargs={"platform": "threads"})
        with (
            patch.object(ThreadsProvider, "_request", side_effect=_stub),
            patch(
                "apps.social_accounts.views._get_provider_for_platform",
                return_value=ThreadsProvider({"app_id": "i", "app_secret": "s"}),
            ),
        ):
            response = authenticated_client.get(url, {"code": "abc123", "state": state})

        assert response.status_code == 302
        account = SocialAccount.objects.get(workspace=workspace, platform="threads", account_platform_id="th-1")
        assert account.oauth_access_token == "long-lived"
        assert account.oauth_refresh_token == "long-lived"
        assert account.token_expires_at is not None

    def test_instagram_redirects_to_account_selection(self, authenticated_client, workspace, user):
        started = timezone.now()
        nonce = "nonce-123"
        state = _sign_state(workspace.id, "instagram", user.id, nonce)
        session = authenticated_client.session
        session[OAUTH_SESSION_KEY] = {"nonce": nonce}
        session.save()

        mock_provider = MagicMock()
        mock_provider.exchange_code.return_value = OAuthTokens(access_token="user-token", refresh_token="refresh")
        mock_provider.refresh_token.return_value = OAuthTokens(access_token="long-lived-user-token", expires_in=5184000)
        mock_provider.get_user_pages.return_value = [
            {
                "id": "17841400000000000",
                "name": "Brightbean",
                "handle": "brightbean",
                "access_token": "page-token",
            }
        ]
        url = reverse("social_accounts:oauth_callback", kwargs={"platform": "instagram"})

        with patch("apps.social_accounts.views._get_provider_for_platform", return_value=mock_provider):
            response = authenticated_client.get(url, {"code": "abc123", "state": state})

        assert response.status_code == 302
        assert response.url == reverse("social_accounts:select_account")
        mock_provider.get_profile.assert_not_called()
        page_data = authenticated_client.session["oauth_page_select"]
        assert page_data["platform"] == "instagram"
        assert page_data["pages"][0]["id"] == "17841400000000000"
        assert page_data["user_tokens"]["access_token"] == "long-lived-user-token"
        # A Page token from a long-lived user token does not expire.
        assert page_data["user_tokens"]["expires_in"] is None
        expiry = parse_datetime(page_data["user_tokens"]["user_expires_at"])
        assert started + timedelta(seconds=5184000) <= expiry <= timezone.now() + timedelta(seconds=5184000)
        mock_provider.refresh_token.assert_called_once_with("user-token")
        mock_provider.get_user_pages.assert_called_once_with("long-lived-user-token")

    def test_instagram_batch_selection_preserves_user_expiry_and_existing_ids(self, authenticated_client, workspace):
        expiry = timezone.now() + timedelta(days=60)
        accounts = [
            SocialAccount.objects.create(
                workspace=workspace,
                platform="instagram",
                account_platform_id=f"ig-{i}",
                oauth_access_token=f"page-{i}",
                account_name=f"Channel {i}",
            )
            for i in range(5)
        ]
        session = authenticated_client.session
        session["oauth_page_select"] = {
            "workspace_id": str(workspace.id),
            "platform": "instagram",
            "user_tokens": {"access_token": "user", "expires_in": None, "user_expires_at": expiry.isoformat()},
            "pages": [{"id": f"ig-{i}", "name": f"Channel {i}", "access_token": f"page-{i}"} for i in range(5)],
        }
        session.save()
        response = authenticated_client.post(
            reverse("social_accounts:select_account"),
            {
                "selected_pages": [f"ig-{i}" for i in range(5)],
            },
        )
        assert response.status_code == 302
        assert SocialAccount.objects.filter(workspace=workspace).count() == 5
        for i, account in enumerate(accounts):
            account.refresh_from_db()
            assert account.oauth_access_token == f"page-{i}"
            assert account.oauth_facebook_user_access_token == "user"
            assert account.facebook_user_token_expires_at == expiry
            assert account.token_expires_at is None
            assert account.analytics_status == "checking"

    def test_tiktok_callback_replays_pkce_verifier(self, authenticated_client, workspace, user):
        """The verifier stashed at connect is read from the session and replayed
        on the TikTok token exchange (callback arrives at the ``social1`` slug)."""
        nonce = "nonce-tiktok"
        verifier = "stored-code-verifier"
        state = _sign_state(workspace.id, "tiktok", user.id, nonce)
        session = authenticated_client.session
        session[OAUTH_SESSION_KEY] = {"nonce": nonce, "code_verifier": verifier}
        session.save()

        mock_provider = MagicMock()
        mock_provider.exchange_code.return_value = OAuthTokens(access_token="tok", refresh_token="r", expires_in=3600)
        mock_provider.get_profile.return_value = AccountProfile(platform_id="open-id-1", name="Test TikTok")

        url = reverse("social_accounts:oauth_callback", kwargs={"platform": "social1"})
        with patch("apps.social_accounts.views._get_provider_for_platform", return_value=mock_provider):
            response = authenticated_client.get(url, {"code": "auth-code", "state": state})

        assert response.status_code == 302
        mock_provider.exchange_code.assert_called_once()
        _, kwargs = mock_provider.exchange_code.call_args
        assert kwargs["code_verifier"] == verifier


class TestPromoteMetaUserToken:
    """The short-lived -> long-lived exchange that makes Page tokens durable."""

    def test_returns_the_long_lived_token(self):
        provider = MagicMock()
        provider.refresh_token.return_value = OAuthTokens(access_token="long-lived", expires_in=5184000)

        result, promoted = promote_meta_user_token(provider, "facebook", OAuthTokens(access_token="short"))

        assert result.access_token == "long-lived"
        assert promoted is True
        provider.refresh_token.assert_called_once_with("short")

    def test_leaves_non_meta_platforms_alone(self):
        provider = MagicMock()
        tokens = OAuthTokens(access_token="linkedin-token")

        assert promote_meta_user_token(provider, "linkedin_company", tokens) == (tokens, False)
        provider.refresh_token.assert_not_called()

    def test_falls_back_to_the_short_lived_token_when_the_exchange_fails(self):
        """A failed exchange must cost the token's lifetime, not the connection.

        The callback wraps everything in a broad except that turns any raise
        into "Failed to connect account", so letting this propagate would break
        connects that used to work — over a durability upgrade, and for reasons
        (a transient Graph 5xx, a rotated app secret) that say nothing about
        whether the grant itself is usable.
        """
        provider = MagicMock()
        provider.refresh_token.side_effect = OAuthError("exchange failed", platform="facebook")
        tokens = OAuthTokens(access_token="short-lived")

        # promoted=False is what tells the caller to keep the short expiry.
        assert promote_meta_user_token(provider, "facebook", tokens) == (tokens, False)

    def test_falls_back_when_the_exchange_fails_at_the_transport(self):
        """A timeout is the likeliest transient, and is not a ProviderError.

        SocialProvider._request only turns HTTP status codes into ProviderError;
        httpx transport failures propagate unwrapped, so catching the narrower
        type would let exactly this case fail the connect.
        """
        provider = MagicMock()
        provider.refresh_token.side_effect = httpx.ReadTimeout("graph timed out")
        tokens = OAuthTokens(access_token="short-lived")

        assert promote_meta_user_token(provider, "facebook", tokens) == (tokens, False)


@pytest.mark.django_db
class TestSelectAccountView:
    def test_bulk_selection_marks_accounts_without_publish_access(self, authenticated_client, workspace):
        session = authenticated_client.session
        session["oauth_page_select"] = {
            "workspace_id": str(workspace.id),
            "platform": "facebook",
            "user_tokens": {"access_token": "long-lived-user-token", "refresh_token": None},
            "pages": [
                {
                    "id": "page-publishable",
                    "name": "Publishable Page",
                    "access_token": "page-token-1",
                    "can_publish": True,
                },
                {
                    "id": "page-read-only",
                    "name": "Read-only Page",
                    "access_token": "page-token-2",
                    "can_publish": False,
                },
            ],
        }
        session.save()

        response = authenticated_client.get(reverse("social_accounts:select_account"))

        assert response.status_code == 200
        body = response.content.decode()
        assert "Select all publishable" in body
        assert "Missing Facebook content publishing access" in body

    def test_an_already_connected_page_is_never_rendered_pre_checked(self, authenticated_client, workspace):
        """Ticking a row re-runs the whole connect, so it must be deliberate.

        Submitting re-runs _create_or_update_account for every ticked row, which
        resets that account's webhook state and queues a fresh subscription. It
        also keeps the checkbox meaning "connect or refresh this" rather than
        "this is connected" — a reading unticking could not act on anyway.
        """
        session = authenticated_client.session
        session["oauth_page_select"] = {
            "workspace_id": str(workspace.id),
            "platform": "facebook",
            "user_tokens": {"access_token": "long-lived-user-token", "refresh_token": None},
            "pages": [
                {
                    "id": "page-demoted",
                    "name": "Demoted Page",
                    "access_token": "page-token",
                    "can_publish": True,
                    "already_connected": True,
                },
            ],
        }
        session.save()

        response = authenticated_client.get(reverse("social_accounts:select_account"))

        assert response.status_code == 200
        match = re.search(r"<input[^>]*value=\"page-demoted\"[^>]*>", response.content.decode())
        assert match is not None, "no checkbox rendered for page-demoted"
        checkbox = match.group(0)
        assert "checked" not in checkbox
        assert "disabled" not in checkbox

    def test_a_fallback_expiry_is_stored_so_the_account_is_seen_as_expiring(self, authenticated_client, workspace):
        """When promotion failed we hold a short-lived token, and the Page token dies with it.

        Storing no expiry would leave is_token_expiring_soon permanently False,
        so nothing would flag the account until a publish simply failed.
        """
        session = authenticated_client.session
        session["oauth_page_select"] = {
            "workspace_id": str(workspace.id),
            "platform": "facebook",
            "user_tokens": {
                "access_token": "short-lived-user-token",
                "refresh_token": None,
                "expires_in": 3600,
            },
            "pages": [{"id": "page-1", "name": "Page One", "access_token": "page-token"}],
        }
        session.save()

        response = authenticated_client.post(reverse("social_accounts:select_account"), {"selected_pages": ["page-1"]})

        assert response.status_code == 302
        account = SocialAccount.objects.get(workspace=workspace, account_platform_id="page-1")
        assert account.token_expires_at is not None

    def test_blank_page_access_token_falls_back_to_user_token(self, authenticated_client, workspace):
        session = authenticated_client.session
        session["oauth_page_select"] = {
            "workspace_id": str(workspace.id),
            "platform": "instagram",
            "user_tokens": {
                "access_token": "user-token",
                "refresh_token": "refresh-token",
            },
            "pages": [
                {
                    "id": "17841400000000000",
                    "name": "Brightbean",
                    "handle": "brightbean",
                    "access_token": "",
                }
            ],
        }
        session.save()

        url = reverse("social_accounts:select_account")
        response = authenticated_client.post(url, {"selected_pages": ["17841400000000000"]})

        assert response.status_code == 302
        account = SocialAccount.objects.get(
            workspace=workspace,
            platform="instagram",
            account_platform_id="17841400000000000",
        )
        assert account.oauth_access_token == "user-token"
        assert account.oauth_refresh_token == "refresh-token"

    def test_facebook_page_without_access_token_is_not_connected(self, authenticated_client, workspace):
        session = authenticated_client.session
        session["oauth_page_select"] = {
            "workspace_id": str(workspace.id),
            "platform": "facebook",
            "user_tokens": {
                "access_token": "user-token",
                "refresh_token": "refresh-token",
            },
            "pages": [
                {
                    "id": "page-1",
                    "name": "Brightbean Page",
                    "access_token": "",
                }
            ],
        }
        session.save()

        url = reverse("social_accounts:select_account")
        response = authenticated_client.post(url, {"selected_pages": ["page-1"]})

        assert response.status_code == 302
        assert not SocialAccount.objects.filter(
            workspace=workspace,
            platform="facebook",
            account_platform_id="page-1",
        ).exists()

    def test_page_without_create_content_task_is_not_connected(self, authenticated_client, workspace):
        session = authenticated_client.session
        session["oauth_page_select"] = {
            "workspace_id": str(workspace.id),
            "platform": "facebook",
            "user_tokens": {"access_token": "long-lived-user-token", "refresh_token": None},
            "pages": [
                {
                    "id": "page-read-only",
                    "name": "Read-only Page",
                    "access_token": "page-token",
                    "tasks": ["ANALYZE"],
                    "can_publish": False,
                }
            ],
        }
        session.save()

        response = authenticated_client.post(
            reverse("social_accounts:select_account"),
            {"selected_pages": ["page-read-only"]},
        )

        assert response.status_code == 302
        assert not SocialAccount.objects.filter(
            workspace=workspace,
            platform="facebook",
            account_platform_id="page-read-only",
        ).exists()


class _StubWebhookProvider:
    """A provider that really implements the webhook methods, like the Meta ones do.

    Not a MagicMock: ``_supports_webhooks`` compares the attribute on the
    provider *class* against the base class's, and ``type(MagicMock())`` has no
    such attribute — auto-speccing only reaches instances.
    """

    def __init__(self, *, error=None):
        self._error = error

    def subscribe_webhooks(self, access_token, account_id):
        if self._error:
            raise self._error
        return True


@pytest.mark.django_db
class TestRetryWebhooksView:
    """Re-running a failed subscription must not require a whole OAuth round trip.

    The warning this button lives in used to say "Reconnect the account to fix
    it" on a card whose Reconnect button only renders for a *broken* connection
    — so a healthy account with a failed subscription asked for an action the
    UI did not offer.
    """

    def _account(self, workspace, **kwargs):
        return SocialAccount.objects.create(
            workspace=workspace,
            platform="facebook",
            account_platform_id="page-1",
            account_name="Test Page",
            oauth_access_token="token123",
            webhooks_active=False,
            webhook_error="stale failure",
            **kwargs,
        )

    def _url(self, workspace, account):
        return reverse(
            "social_accounts:retry_webhooks",
            kwargs={"workspace_id": workspace.id, "account_id": account.id},
        )

    def test_a_successful_retry_clears_the_warning(self, authenticated_client, workspace):
        account = self._account(workspace)

        with patch("apps.social_accounts.webhooks._get_provider_for_platform", return_value=_StubWebhookProvider()):
            response = authenticated_client.post(self._url(workspace, account))

        assert response.status_code == 302
        account.refresh_from_db()
        assert account.webhooks_active is True
        assert account.webhook_error == ""

    def test_htmx_gets_the_re_rendered_card(self, authenticated_client, workspace):
        """The button swaps its own card, so the warning has to disappear with it."""
        account = self._account(workspace)

        with patch("apps.social_accounts.webhooks._get_provider_for_platform", return_value=_StubWebhookProvider()):
            response = authenticated_client.post(self._url(workspace, account), HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        body = response.content.decode()
        assert f'id="account-{account.id}"' in body
        assert "Real-time comments are off" not in body

    def test_a_still_failing_retry_re_renders_the_warning(self, authenticated_client, workspace):
        account = self._account(workspace)
        provider = _StubWebhookProvider(error=RuntimeError("still no"))

        with patch("apps.social_accounts.webhooks._get_provider_for_platform", return_value=provider):
            response = authenticated_client.post(self._url(workspace, account), HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        body = response.content.decode()
        assert "Some real-time inbox updates are unavailable" in body
        # Still retryable, so the card keeps offering the retry rather than
        # sending the user to OAuth for a transient failure.
        assert "Try again" in body

    def test_an_auth_failure_offers_reconnect_instead_of_another_retry(self, authenticated_client, workspace):
        """A grant that cannot satisfy the call must not hand back a retry button."""
        from providers.exceptions import APIError

        account = self._account(workspace)
        provider = _StubWebhookProvider(error=APIError("nope", status_code=403))

        with patch("apps.social_accounts.webhooks._get_provider_for_platform", return_value=provider):
            response = authenticated_client.post(self._url(workspace, account), HTTP_HX_REQUEST="true")

        body = response.content.decode()
        assert "Reconnect" in body
        assert "Try again" not in body

    def test_a_disconnected_account_is_not_dialled_out_for(self, authenticated_client, workspace):
        """The token is known bad; the call would spend a round trip to be refused."""
        account = self._account(workspace, connection_status=SocialAccount.ConnectionStatus.ERROR)

        with patch("apps.social_accounts.webhooks._get_provider_for_platform") as build:
            response = authenticated_client.post(self._url(workspace, account))

        assert response.status_code == 302
        build.assert_not_called()

    def test_an_unhealthy_account_is_never_offered_the_retry_button(self, authenticated_client, workspace):
        """Otherwise the card shows a button the endpoint provably refuses.

        A retryable webhook failure followed by a failed health check leaves
        webhooks_active=False on an ERROR connection — a state where "Try again"
        can only ever be a no-op. The card has to offer the reconnect instead.
        """
        self._account(workspace, connection_status=SocialAccount.ConnectionStatus.ERROR)

        response = authenticated_client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))

        body = response.content.decode()
        assert "Real-time comments are off" not in body
        assert "Try again" not in body
        assert "Reconnect" in body

    def test_the_stale_card_is_answered_with_the_reconnect_state(self, authenticated_client, workspace):
        """A card rendered while healthy can still POST after the account breaks.

        Returning the unchanged card would make the press look broken; the swap
        has to come back showing what actually helps.
        """
        account = self._account(workspace, connection_status=SocialAccount.ConnectionStatus.ERROR)

        response = authenticated_client.post(self._url(workspace, account), HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        body = response.content.decode()
        assert "Try again" not in body
        assert "Reconnect" in body

    def test_a_token_expiring_account_may_still_retry(self, authenticated_client, workspace):
        """The token has not expired yet, so the subscription can genuinely succeed."""
        account = self._account(workspace, connection_status=SocialAccount.ConnectionStatus.TOKEN_EXPIRING)

        with patch("apps.social_accounts.webhooks._get_provider_for_platform", return_value=_StubWebhookProvider()):
            authenticated_client.post(self._url(workspace, account))

        account.refresh_from_db()
        assert account.webhooks_active is True

    def test_a_press_refunds_the_automatic_retry_budget(self, authenticated_client, workspace):
        """An explicit press is a fresh mandate, even on a capped-out account."""
        from apps.social_accounts.webhooks import MAX_AUTOMATIC_RETRIES

        account = self._account(workspace, webhook_retry_count=MAX_AUTOMATIC_RETRIES)

        with patch("apps.social_accounts.webhooks._get_provider_for_platform", return_value=_StubWebhookProvider()):
            authenticated_client.post(self._url(workspace, account))

        account.refresh_from_db()
        assert account.webhooks_active is True
        assert account.webhook_retry_count == 0

    def test_requires_post(self, authenticated_client, workspace):
        account = self._account(workspace)
        assert authenticated_client.get(self._url(workspace, account)).status_code == 405

    def test_requires_authentication(self, client, workspace):
        account = self._account(workspace)
        response = client.post(self._url(workspace, account))
        assert response.status_code == 302
        assert "/accounts/" in response.url

    def test_requires_the_manage_social_accounts_permission(self, client, user, organization, workspace):
        """The endpoint mutates state and calls out to the platform — a viewer must not."""
        from apps.members.models import OrgMembership, WorkspaceMembership

        OrgMembership.objects.create(user=user, organization=organization, org_role="member")
        WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="viewer")
        client.force_login(user)
        account = self._account(workspace)

        with patch("apps.social_accounts.webhooks._get_provider_for_platform") as build:
            response = client.post(self._url(workspace, account))

        assert response.status_code == 403
        build.assert_not_called()

    def test_another_workspaces_account_is_not_reachable(self, authenticated_client, workspace, organization):
        from apps.workspaces.models import Workspace

        other = Workspace.objects.create(name="Other WS", organization=organization)
        account = self._account(other)
        url = reverse(
            "social_accounts:retry_webhooks",
            kwargs={"workspace_id": workspace.id, "account_id": account.id},
        )
        assert authenticated_client.post(url).status_code == 404


@pytest.mark.django_db
class TestDisconnectView:
    def test_disconnect_removes_account(self, authenticated_client, workspace):
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="facebook",
            account_platform_id="123",
            account_name="Test Page",
            oauth_access_token="token123",
        )
        url = reverse(
            "social_accounts:disconnect",
            kwargs={"workspace_id": workspace.id, "account_id": account.id},
        )
        with patch("providers.get_provider") as mock:
            mock_provider = MagicMock()
            mock_provider.revoke_token.return_value = True
            mock.return_value = mock_provider
            response = authenticated_client.post(url)

        assert response.status_code == 302
        assert SocialAccount.objects.filter(pk=account.pk).count() == 0

    def test_youtube_revokes_the_grant_with_the_refresh_token(
        self, authenticated_client, workspace, django_capture_on_commit_callbacks
    ):
        """Google refuses an expired access token, and ours lives an hour, so
        revoking with it would usually leave the grant live."""
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="youtube",
            account_platform_id="UC123",
            account_name="Test Channel",
            oauth_access_token="stale-access-token",
            oauth_refresh_token="refresh-token",
        )
        url = reverse(
            "social_accounts:disconnect",
            kwargs={"workspace_id": workspace.id, "account_id": account.id},
        )
        with (
            patch("apps.social_accounts.views.unsubscribe_account_webhooks"),
            patch("providers.get_provider") as mock,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = authenticated_client.post(url)

        assert response.status_code == 302
        mock.return_value.revoke_token.assert_called_once_with("refresh-token")
        assert not SocialAccount.objects.filter(pk=account.pk).exists()

    def test_mastodon_revokes_on_the_accounts_own_instance(self, authenticated_client, workspace):
        """A Mastodon grant lives on the account's instance, under that
        instance's app registration; the org's credentials carry neither."""
        from apps.social_accounts.models import MastodonAppRegistration

        MastodonAppRegistration.objects.create(
            instance_url="https://mastodon.example",
            client_id="masto-client-id",
            client_secret="masto-client-secret",
        )
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="mastodon",
            account_platform_id="42",
            account_name="Test Masto",
            instance_url="https://mastodon.example",
            oauth_access_token="masto-token",
        )
        url = reverse(
            "social_accounts:disconnect",
            kwargs={"workspace_id": workspace.id, "account_id": account.id},
        )
        # is_safe_url is patched to keep the resolver's SSRF check off the network.
        with (
            patch("apps.common.validators.is_safe_url", return_value=True),
            patch("apps.social_accounts.views.unsubscribe_account_webhooks"),
            patch("providers.mastodon.MastodonProvider._request") as request,
        ):
            response = authenticated_client.post(url)

        assert response.status_code == 302
        request.assert_called_once_with(
            "POST",
            "https://mastodon.example/oauth/revoke",
            data={
                "client_id": "masto-client-id",
                "client_secret": "masto-client-secret",
                "token": "masto-token",
            },
        )
        assert not SocialAccount.objects.filter(pk=account.pk).exists()

    def test_disconnect_requires_post(self, authenticated_client, workspace):
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="facebook",
            account_platform_id="123",
            account_name="Test Page",
        )
        url = reverse(
            "social_accounts:disconnect",
            kwargs={"workspace_id": workspace.id, "account_id": account.id},
        )
        response = authenticated_client.get(url)
        assert response.status_code == 405


@pytest.mark.django_db
class TestDisconnectConfirmation:
    """The confirmation has to say what disconnect does: the privacy policy
    promises it, and platform reviewers read one against the other."""

    def _card_text(self, client, workspace, platform):
        SocialAccount.objects.create(
            workspace=workspace,
            platform=platform,
            account_platform_id="1",
            account_name="Test Channel",
        )
        response = client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))
        assert response.status_code == 200
        return " ".join(response.content.decode().split())

    def test_youtube_says_access_is_revoked_and_data_deleted(self, authenticated_client, workspace):
        text = self._card_text(authenticated_client, workspace, "youtube")

        assert "Disconnect <strong>Test Channel</strong>?" in text
        assert "This revokes BrightBean's access to the account." in text
        assert "YouTube data, analytics and copied comments are deleted immediately" in text
        assert "original uploads and posts shared with other channels stay" in text
        assert "Historical data will be preserved" not in text
        assert "removes the account from BrightBean only" not in text

    def test_facebook_says_the_grant_is_kept(self, authenticated_client, workspace):
        text = self._card_text(authenticated_client, workspace, "facebook")

        assert "This removes the account from BrightBean only." in text
        assert "Facebook &rsaquo; Settings &rsaquo; Apps and Websites" in text
        assert "deleted from BrightBean" in text
        assert "revokes BrightBean's access" not in text

    def test_a_platform_without_revocation_does_not_claim_it(self, authenticated_client, workspace):
        text = self._card_text(authenticated_client, workspace, "pinterest")

        assert "remove BrightBean in your Pinterest settings" in text
        assert "deleted from BrightBean" in text
        assert "revokes BrightBean's access" not in text


@pytest.mark.django_db
class TestBlueskyConnectView:
    def test_get_shows_form(self, authenticated_client, workspace):
        url = reverse(
            "social_accounts:connect_bluesky",
            kwargs={"workspace_id": workspace.id},
        )
        response = authenticated_client.get(url)
        assert response.status_code == 200
        assert b"Connect Bluesky" in response.content

    def test_post_requires_handle_and_password(self, authenticated_client, workspace):
        url = reverse(
            "social_accounts:connect_bluesky",
            kwargs={"workspace_id": workspace.id},
        )
        response = authenticated_client.post(url, {"handle": "", "app_password": ""})
        assert response.status_code == 200


@pytest.mark.django_db
class TestMastodonConnectView:
    def test_get_shows_form(self, authenticated_client, workspace):
        url = reverse(
            "social_accounts:connect_mastodon",
            kwargs={"workspace_id": workspace.id},
        )
        response = authenticated_client.get(url)
        assert response.status_code == 200
        assert b"Connect Mastodon" in response.content
