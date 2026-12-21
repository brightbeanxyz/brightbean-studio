"""Tests for the Google Business Profile provider's location lookup and posting.

Requests go through a real ``httpx.MockTransport``, so what is asserted is the
request Brightbean actually sends to Google: the URL, the query string and the
body.
"""

import json
from unittest.mock import patch

import httpx
import pytest

from providers.exceptions import PublishError
from providers.google_business import (
    ACCOUNTS_API,
    BUSINESS_INFO_API,
    LOCATION_READ_MASK,
    POSTS_API,
    GoogleBusinessProvider,
)
from providers.types import PublishContent

TOKEN = "ya29.token"
_REAL_CLIENT = httpx.Client

PERSONAL = "accounts/111"
GROUP = "accounts/222"
LOCATION = {
    "name": "locations/456",
    "title": "Acme Robotics",
    "storefrontAddress": {"addressLines": ["1 High Street", "London"]},
    "phoneNumbers": {"primaryPhone": "+44 20 0000 0000"},
}


class FakeGoogle:
    """Answers the Account Management, Business Information and v4 posts APIs."""

    def __init__(self, locations_by_account: dict[str, list[dict]]):
        self.locations_by_account = locations_by_account
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        if url == f"{ACCOUNTS_API}/accounts":
            return httpx.Response(200, json={"accounts": [{"name": a} for a in self.locations_by_account]})
        for account, locations in self.locations_by_account.items():
            if url == f"{BUSINESS_INFO_API}/{account}/locations":
                # The real API refuses a list without a readMask.
                if not request.url.params.get("readMask"):
                    return httpx.Response(
                        400,
                        json={"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "read_mask"}},
                    )
                return httpx.Response(200, json={"locations": locations} if locations else {})
        if url.startswith(f"{POSTS_API}/") and url.endswith("/localPosts"):
            parent = url[len(POSTS_API) + 1 : -len("/localPosts")]
            return httpx.Response(200, json={"name": f"{parent}/localPosts/789", "searchUrl": "https://g.co/x"})
        return httpx.Response(404, json={"error": {"code": 404, "message": url}})

    def urls(self) -> list[str]:
        return [str(r.url).split("?")[0] for r in self.requests]


@pytest.fixture
def google_with():
    def install(locations_by_account: dict[str, list[dict]]) -> FakeGoogle:
        fake = FakeGoogle(locations_by_account)

        def client(*args, **kwargs):
            return _REAL_CLIENT(*args, transport=httpx.MockTransport(fake), **kwargs)

        patcher = patch("providers.base.httpx.Client", client)
        patcher.start()
        installed.append(patcher)
        return fake

    installed: list = []
    yield install
    for p in installed:
        p.stop()


def _provider(**credentials) -> GoogleBusinessProvider:
    return GoogleBusinessProvider({"client_id": "id", "client_secret": "secret", **credentials})


class TestGetProfile:
    def test_lists_locations_with_a_read_mask(self, google_with):
        google = google_with({PERSONAL: [LOCATION]})

        profile = _provider().get_profile(TOKEN)

        assert profile.platform_id == "locations/456"
        assert profile.name == "Acme Robotics"
        assert profile.extra["address"] == "1 High Street, London"
        assert profile.extra["phone"] == "+44 20 0000 0000"
        listing = next(r for r in google.requests if r.url.path.endswith("/locations"))
        assert listing.url.params["readMask"] == LOCATION_READ_MASK

    def test_finds_the_location_under_a_business_account_listed_second(self, google_with):
        # Google lists the personal account first; the business sits in a group.
        google_with({PERSONAL: [], GROUP: [LOCATION]})

        profile = _provider().get_profile(TOKEN)

        assert profile.platform_id == "locations/456"
        assert profile.extra["account_id"] == GROUP

    def test_no_location_anywhere_falls_back_to_the_account(self, google_with):
        google_with({PERSONAL: []})

        profile = _provider().get_profile(TOKEN)

        assert profile.platform_id == PERSONAL

    def test_no_account_is_an_error(self, google_with):
        google_with({})

        with pytest.raises(PublishError, match="No Google Business accounts"):
            _provider().get_profile(TOKEN)


class TestPublish:
    def test_posts_under_the_account_that_owns_the_connected_location(self, google_with):
        other = {"name": "locations/999", "title": "Other"}
        google = google_with({PERSONAL: [other], GROUP: [LOCATION]})

        result = _provider(location_id="locations/456").publish_post(TOKEN, PublishContent(text="Hello"))

        assert google.urls()[-1] == f"{POSTS_API}/{GROUP}/locations/456/localPosts"
        assert json.loads(google.requests[-1].content)["summary"] == "Hello"
        assert result.platform_post_id == f"{GROUP}/locations/456/localPosts/789"

    def test_without_a_connected_location_uses_the_first_found(self, google_with):
        google = google_with({PERSONAL: [], GROUP: [LOCATION]})

        _provider().publish_post(TOKEN, PublishContent(text="Hello"))

        assert google.urls()[-1] == f"{POSTS_API}/{GROUP}/locations/456/localPosts"

    def test_configured_account_and_location_skip_the_lookup(self, google_with):
        google = google_with({})

        _provider(account_id=GROUP, location_id="locations/456").publish_post(TOKEN, PublishContent(text="Hi"))

        assert google.urls() == [f"{POSTS_API}/{GROUP}/locations/456/localPosts"]

    def test_a_full_v4_location_name_is_used_as_is(self, google_with):
        google = google_with({})

        _provider(location_id=f"{GROUP}/locations/456").publish_post(TOKEN, PublishContent(text="Hi"))

        assert google.urls() == [f"{POSTS_API}/{GROUP}/locations/456/localPosts"]

    def test_a_connected_location_that_is_gone_fails_permanently(self, google_with):
        google = google_with({PERSONAL: [LOCATION]})

        with pytest.raises(PublishError, match="No locations found") as excinfo:
            _provider(location_id="locations/000").publish_post(TOKEN, PublishContent(text="Hi"))

        assert excinfo.value.retryable is False
        assert not any(u.endswith("/localPosts") for u in google.urls())
