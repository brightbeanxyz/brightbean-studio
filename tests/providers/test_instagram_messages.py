"""Instagram session provider coverage lives in its current API surface."""

from unittest.mock import MagicMock

import pytest

from providers.exceptions import OAuthError
from providers.instagram import InstagramProvider
from providers.instagram_session import InstagramSessionProvider


def test_instagram_meta_provider_keeps_graph_oauth():
    provider = InstagramProvider({"client_id": "meta-app", "client_secret": "meta-secret"})
    assert provider.auth_type.value == "oauth2"
    assert "instagram_basic" in provider.required_scopes
    assert provider.get_auth_url("https://example.com/cb", "state").startswith("https://www.facebook.com/")


def test_instagram_session_uses_private_session_auth_not_oauth():
    provider = InstagramSessionProvider({})
    assert provider.auth_type.value == "session"
    assert provider.required_scopes == []
    with pytest.raises(OAuthError, match="username/password"):
        provider.get_auth_url("https://example.com/cb", "state")


def test_session_login_serializes_client_settings(monkeypatch):
    from providers import instagram_session

    client = MagicMock()
    client.get_settings.return_value = {"uuid": "session-id"}
    monkeypatch.setattr(instagram_session, "_import_instagrapi", lambda: MagicMock(Client=lambda: client))
    tokens = InstagramSessionProvider({}).create_session("user", "password")
    client.login.assert_called_once_with("user", "password", verification_code="")
    assert tokens.token_type == "Session"
    assert "session-id" in tokens.access_token
