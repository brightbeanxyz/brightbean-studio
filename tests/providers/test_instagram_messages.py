"""Instagram session provider coverage lives in its current API surface."""

from unittest.mock import MagicMock

import pytest

from providers.exceptions import OAuthError
from providers.instagram import InstagramProvider


def test_instagram_uses_session_auth_not_oauth():
    provider = InstagramProvider({})
    assert provider.auth_type.value == "session"
    assert provider.required_scopes == []
    with pytest.raises(OAuthError, match="username/password"):
        provider.get_auth_url("https://example.com/cb", "state")


def test_session_login_serializes_client_settings(monkeypatch):
    from providers import instagram

    client = MagicMock()
    client.get_settings.return_value = {"uuid": "session-id"}
    monkeypatch.setattr(instagram, "_import_instagrapi", lambda: MagicMock(Client=lambda: client))
    tokens = InstagramProvider({}).create_session("user", "password")
    client.login.assert_called_once_with("user", "password", verification_code="")
    assert tokens.token_type == "Session"
    assert "session-id" in tokens.access_token
