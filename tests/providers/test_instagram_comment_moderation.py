"""Hide and delete calls, identical on both Instagram connections."""

from unittest.mock import MagicMock

import pytest

from providers.exceptions import APIError
from providers.instagram import InstagramProvider
from providers.instagram_login import InstagramLoginProvider

CREDS = {"client_id": "id", "client_secret": "secret", "ig_user_id": "ig-1"}
PROVIDERS = [
    pytest.param(InstagramProvider, "https://graph.facebook.com/v25.0", id="facebook-login"),
    pytest.param(InstagramLoginProvider, "https://graph.instagram.com/v25.0", id="instagram-login"),
]


def _provider(cls, payload):
    provider = cls(CREDS)
    provider._request = MagicMock(return_value=MagicMock(json=MagicMock(return_value=payload)))
    return provider


@pytest.mark.parametrize(("cls", "host"), PROVIDERS)
@pytest.mark.parametrize(("hidden", "value"), [(True, "true"), (False, "false")])
def test_hide(cls, host, hidden, value):
    provider = _provider(cls, {"success": True})
    provider.set_comment_hidden("tok", "179", hidden)
    provider._request.assert_called_once_with("POST", f"{host}/179", access_token="tok", params={"hide": value})


@pytest.mark.parametrize(("cls", "host"), PROVIDERS)
def test_delete(cls, host):
    provider = _provider(cls, {"success": True})
    provider.delete_comment("tok", "179")
    provider._request.assert_called_once_with("DELETE", f"{host}/179", access_token="tok")


@pytest.mark.parametrize(("cls", "host"), PROVIDERS)
@pytest.mark.parametrize("payload", [{}, {"success": False}, [], None])
def test_an_unconfirmed_answer_is_an_error(cls, host, payload):
    with pytest.raises(APIError) as caught:
        _provider(cls, payload).delete_comment("tok", "179")
    assert caught.value.status_code is None
    assert caught.value.retryable


@pytest.mark.parametrize(("cls", "host"), PROVIDERS)
@pytest.mark.parametrize("comment_id", ["", "me", "179/replies", "179?x=1", "../179"])
def test_a_malformed_id_is_never_sent(cls, host, comment_id):
    provider = _provider(cls, {"success": True})
    with pytest.raises(APIError):
        provider.delete_comment("tok", comment_id)
    provider._request.assert_not_called()
