"""RedditProvider: Reddit reached through Composio's proxy and tools.

Nothing here touches the network. ``FakeComposio`` stands in for
``RedditProvider._composio`` and answers the way the live API was seen to.
"""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from providers import reddit
from providers.exceptions import APIError, PublishError, RateLimitError
from providers.reddit import (
    MAX_PROXY_QUERY_BYTES,
    REDDIT_SCOPES,
    RedditProvider,
    clean_subreddit_name,
    composio_user_id,
    connection_token,
    split_connection_token,
)
from providers.types import PostType, PublishContent

TOKEN = "ca_abc123:acme_store"
NOW = 1_800_000_000.0


class FakeComposio:
    """Records every Composio call and answers from a script.

    ``reddit`` maps ``"METHOD /endpoint"`` to Reddit's parsed body, to a
    ``(status, body)`` pair, or to a list of those consumed one per call.
    """

    def __init__(self, reddit=None, tools=None, rest=None):
        self.reddit = reddit or {}
        self.tools = tools or {}
        self.rest = rest or {}
        self.calls: list[tuple] = []

    def __call__(self, method, path, payload=None, *, params=None):
        self.calls.append((method, path, payload, params))
        if path == "/tools/execute/proxy":
            key = f"{payload['method']} {payload['endpoint']}"
            answer = self.reddit[key]
            if isinstance(answer, list):
                answer = answer.pop(0) if len(answer) > 1 else answer[0]
            status, data = answer if isinstance(answer, tuple) else (200, answer)
            return {"status": status, "data": data, "headers": {}}
        if path.startswith("/tools/execute/"):
            return self.tools[path.rsplit("/", 1)[1]]
        return self.rest[f"{method} {path}"]

    def proxied(self, key=None):
        """The proxy calls made, as ``(key, query dict, body)``."""
        out = []
        for _method, path, payload, _params in self.calls:
            if path != "/tools/execute/proxy":
                continue
            call_key = f"{payload['method']} {payload['endpoint']}"
            query = {p["name"]: p["value"] for p in payload.get("parameters", [])}
            if key is None or key == call_key:
                out.append((call_key, query, payload.get("body")))
        return out


class Cache(dict):
    def set(self, key, value, timeout):
        self[key] = value


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(reddit.time, "sleep", lambda _seconds: None)


def make(monkeypatch, fake, **credentials):
    provider = RedditProvider(
        {
            "composio_api_key": "ak_test",
            "composio_auth_config_id": "ac_cfg",
            "subreddit": "Acme",
            "composio_user_id": "brightbean-ws1",
            **credentials,
        }
    )
    monkeypatch.setattr(provider, "_composio", fake)
    return provider


def submitted(name="t3_abc", url="https://www.reddit.com/r/Acme/comments/abc/hello/"):
    return {"json": {"errors": [], "data": {"name": name, "id": name[3:], "url": url}}}


def listing(kind, *things):
    return {"data": {"children": [{"kind": kind, "data": thing} for thing in things], "after": None}}


# ----------------------------------------------------------------------
# Names and tokens
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Acme", "Acme"),
        ("r/Acme", "Acme"),
        (" /r/acme_sandbox/ ", "acme_sandbox"),
        ("u_acme_store", "u_acme_store"),
        ("", None),
        ("r/", None),
        ("has space", None),
        ("https://www.reddit.com/r/Acme", None),
        ("a", None),
    ],
)
def test_clean_subreddit_name(raw, expected):
    assert clean_subreddit_name(raw) == expected


def test_connection_token_round_trips():
    assert split_connection_token(connection_token("ca_abc-1_2", "acme_store")) == ("ca_abc-1_2", "acme_store")


def test_bare_connection_id_has_no_username():
    assert split_connection_token("ca_abc123") == ("ca_abc123", "")
    assert split_connection_token("") == ("", "")
    assert split_connection_token(None) == ("", "")


def test_composio_user_is_per_workspace():
    assert composio_user_id("ws-1") == "brightbean-ws-1"
    assert composio_user_id("ws-1") != composio_user_id("ws-2")


def test_registered_and_brokered():
    from providers import PROVIDER_REGISTRY
    from providers.types import AuthType

    provider = PROVIDER_REGISTRY["reddit"]()
    # Not SESSION: the platform must only be offered once a Composio key is set.
    assert provider.auth_type is AuthType.OAUTH2
    assert PostType.CAROUSEL in provider.supported_post_types
    with pytest.raises(NotImplementedError):
        provider.get_auth_url("https://app.example/cb", "state")


# ----------------------------------------------------------------------
# Connecting
# ----------------------------------------------------------------------


def test_start_connection_uses_the_configured_auth_config(monkeypatch):
    fake = FakeComposio(
        rest={
            "POST /connected_accounts/link": {
                "redirect_url": "https://connect.composio.dev/link/lk_1",
                "connected_account_id": "ca_new",
            }
        }
    )
    provider = make(monkeypatch, fake)

    assert provider.start_connection("brightbean-ws1", "https://app.example/cb?state=s") == (
        "https://connect.composio.dev/link/lk_1",
        "ca_new",
    )
    assert fake.calls == [
        (
            "POST",
            "/connected_accounts/link",
            {"auth_config_id": "ac_cfg", "user_id": "brightbean-ws1", "callback_url": "https://app.example/cb?state=s"},
            None,
        )
    ]


def test_start_connection_reuses_an_auth_config_it_made_before(monkeypatch):
    fake = FakeComposio(
        rest={
            "GET /auth_configs": {
                "items": [
                    {"id": "ac_other", "name": "something-else", "toolkit": {"slug": "reddit"}, "status": "ENABLED"},
                    {"id": "ac_old", "name": "brightbean-reddit", "toolkit": {"slug": "reddit"}, "status": "DISABLED"},
                    {"id": "ac_mine", "name": "brightbean-reddit", "toolkit": {"slug": "reddit"}, "status": "ENABLED"},
                ]
            },
            "POST /connected_accounts/link": {"redirect_url": "https://c.example/l", "connected_account_id": "ca_new"},
        }
    )
    provider = make(monkeypatch, fake, composio_auth_config_id="")

    provider.start_connection("u", "https://app.example/cb")

    assert fake.calls[-1][2]["auth_config_id"] == "ac_mine"
    assert not any(call[:2] == ("POST", "/auth_configs") for call in fake.calls)


def test_start_connection_creates_the_auth_config_with_every_scope(monkeypatch):
    fake = FakeComposio(
        rest={
            "GET /auth_configs": {"items": []},
            "POST /auth_configs": {"auth_config": {"id": "ac_made"}},
            "POST /connected_accounts/link": {"redirect_url": "https://c.example/l", "connected_account_id": "ca_new"},
        }
    )
    provider = make(monkeypatch, fake, composio_auth_config_id="")

    provider.start_connection("u", "https://app.example/cb")

    created = next(call[2] for call in fake.calls if call[:2] == ("POST", "/auth_configs"))
    assert created["toolkit"] == {"slug": "reddit"}
    assert created["auth_config"]["type"] == "use_composio_managed_auth"
    assert set(created["auth_config"]["credentials"]["scopes"].split(",")) == set(REDDIT_SCOPES)
    # What the inbox and the NSFW / spoiler / pin switches need beyond Composio's defaults.
    assert {"modposts", "privatemessages", "mysubreddits"} <= set(REDDIT_SCOPES)
    assert fake.calls[-1][2]["auth_config_id"] == "ac_made"


def test_a_link_that_is_not_https_is_refused(monkeypatch):
    fake = FakeComposio(
        rest={"POST /connected_accounts/link": {"redirect_url": "javascript:alert(1)", "connected_account_id": "ca"}}
    )

    with pytest.raises(APIError):
        make(monkeypatch, fake).start_connection("u", "https://app.example/cb")


def test_connection_status(monkeypatch):
    fake = FakeComposio(rest={"GET /connected_accounts/ca_abc123": {"status": "active"}})
    provider = make(monkeypatch, fake)

    assert provider.connection_status("ca_abc123") == "ACTIVE"
    assert provider.validate_token(TOKEN) is True


def test_reddit_username_asks_reddit_once(monkeypatch):
    fake = FakeComposio(reddit={"GET /api/v1/me": {"name": "acme_store"}})
    provider = make(monkeypatch, fake)

    assert provider.reddit_username("ca_abc123") == "acme_store"
    assert provider.reddit_username("ca_abc123") == "acme_store"
    assert len(fake.proxied("GET /api/v1/me")) == 1


def test_moderated_subreddits_leaves_out_the_profile(monkeypatch):
    fake = FakeComposio(
        reddit={
            "GET /subreddits/mine/moderator": listing(
                "t5",
                {
                    "name": "t5_aaa111",
                    "display_name": "Acme",
                    "title": "Acme",
                    "subscribers": 691,
                    "community_icon": "https://styles.redditmedia.com/icon.png?s=1",
                },
                {"name": "t5_profile", "display_name": "u_acme_store", "title": "", "subscribers": 0},
                {"name": "t5_bbb222", "display_name": "acme_sandbox", "title": "", "subscribers": 2},
            )
        }
    )

    subreddits = make(monkeypatch, fake).moderated_subreddits(TOKEN)

    assert subreddits == [
        {
            "id": "t5_aaa111",
            "name": "Acme",
            "handle": "r/Acme",
            "subreddit": "Acme",
            "picture": "https://styles.redditmedia.com/icon.png?s=1",
            "followers_count": 691,
        },
        {
            "id": "t5_bbb222",
            "name": "r/acme_sandbox",
            "handle": "r/acme_sandbox",
            "subreddit": "acme_sandbox",
            "picture": None,
            "followers_count": 2,
        },
    ]


def test_get_profile_describes_the_subreddit(monkeypatch):
    fake = FakeComposio(
        reddit={
            "GET /r/Acme/about": {
                "kind": "t5",
                "data": {
                    "name": "t5_aaa111",
                    "display_name": "Acme",
                    "title": "Acme Community",
                    "subscribers": 691,
                    "user_is_moderator": True,
                    "user_is_banned": False,
                    "subreddit_type": "public",
                    "submission_type": "any",
                },
            }
        }
    )

    profile = make(monkeypatch, fake).get_profile(TOKEN)

    assert (profile.platform_id, profile.name, profile.handle, profile.follower_count) == (
        "t5_aaa111",
        "Acme Community",
        "r/Acme",
        691,
    )
    assert profile.extra["is_moderator"] is True
    assert profile.extra["is_banned"] is False


def test_an_account_without_a_subreddit_asks_for_a_reconnect(monkeypatch):
    provider = make(monkeypatch, FakeComposio(), subreddit="")

    with pytest.raises(APIError) as excinfo:
        provider.get_profile(TOKEN)

    assert excinfo.value.status_code == 401
    assert excinfo.value.retryable is False


def test_revoke_deletes_the_connection(monkeypatch):
    fake = FakeComposio(rest={"DELETE /connected_accounts/ca_abc123": {"success": True}})

    assert make(monkeypatch, fake).revoke_token(TOKEN) is True
    assert fake.calls[0][:2] == ("DELETE", "/connected_accounts/ca_abc123")


def test_revoke_without_a_key_or_a_connection_does_nothing(monkeypatch):
    fake = FakeComposio()

    assert make(monkeypatch, fake, composio_api_key="").revoke_token(TOKEN) is False
    assert make(monkeypatch, fake).revoke_token("") is False
    assert fake.calls == []


# ----------------------------------------------------------------------
# Publishing
# ----------------------------------------------------------------------


def test_text_post_travels_in_the_query_string(monkeypatch):
    fake = FakeComposio(reddit={"POST /api/submit": submitted()})
    provider = make(monkeypatch, fake)

    result = provider.publish_post(TOKEN, PublishContent(title=" Hello ", text="Body & more"))

    assert result.platform_post_id == "t3_abc"
    assert result.url == "https://www.reddit.com/r/Acme/comments/abc/hello/"
    ((_, query, body),) = fake.proxied()
    assert body is None  # Reddit ignores a JSON body on this endpoint
    assert query == {
        "api_type": "json",
        "sr": "Acme",
        "kind": "self",
        "title": "Hello",
        "resubmit": "true",
        "raw_json": "1",
        "text": "Body & more",
    }
    payload = fake.calls[0][2]
    assert payload["connected_account_id"] == "ca_abc123"  # the username is not sent to Composio
    assert payload["user_id"] == "brightbean-ws1"


def test_link_post_sends_the_url_and_not_the_caption(monkeypatch):
    fake = FakeComposio(reddit={"POST /api/submit": submitted()})

    make(monkeypatch, fake).publish_post(
        TOKEN, PublishContent(title="Hello", text="ignored", link_url="https://example.com/blog?a=1&b=2")
    )

    ((_, query, _body),) = fake.proxied()
    assert query["kind"] == "link"
    assert query["url"] == "https://example.com/blog?a=1&b=2"
    assert "text" not in query


def test_options_ride_on_the_submission_and_the_pin_follows(monkeypatch):
    fake = FakeComposio(
        reddit={"POST /api/submit": submitted(), "POST /api/set_subreddit_sticky": {"json": {"errors": []}}}
    )
    extra = {
        "reddit_flair_id": "flair-1",
        "reddit_flair_text": "News",
        "reddit_nsfw": True,
        "reddit_spoiler": True,
        "reddit_sticky": True,
    }

    result = make(monkeypatch, fake).publish_post(TOKEN, PublishContent(title="Hello", text="Body", extra=extra))

    submit, sticky = fake.proxied()
    assert {k: submit[1][k] for k in ("flair_id", "flair_text", "nsfw", "spoiler")} == {
        "flair_id": "flair-1",
        "flair_text": "News",
        "nsfw": "true",
        "spoiler": "true",
    }
    assert sticky[0] == "POST /api/set_subreddit_sticky"
    assert sticky[1] == {"api_type": "json", "id": "t3_abc", "state": "true"}
    assert "warnings" not in result.extra


def test_a_refused_pin_does_not_fail_a_post_that_is_already_live(monkeypatch):
    fake = FakeComposio(
        reddit={"POST /api/submit": submitted(), "POST /api/set_subreddit_sticky": (403, {"message": "Forbidden"})}
    )

    result = make(monkeypatch, fake).publish_post(
        TOKEN, PublishContent(title="Hello", text="Body", extra={"reddit_sticky": True})
    )

    assert result.platform_post_id == "t3_abc"
    assert result.extra["warnings"] == ["Could not pin the post."]


def test_a_long_body_goes_through_composios_tool(monkeypatch):
    body = "x" * (MAX_PROXY_QUERY_BYTES + 1)
    fake = FakeComposio(
        reddit={"POST /api/marknsfw": {}, "POST /api/spoiler": {}},
        tools={
            "REDDIT_CREATE_REDDIT_POST": {
                "successful": True,
                "data": {"id": "long1", "name": "t3_long1", "url": "https://www.reddit.com/r/Acme/comments/long1/"},
            }
        },
    )

    result = make(monkeypatch, fake).publish_post(
        TOKEN,
        PublishContent(title="Hello", text=body, extra={"reddit_nsfw": True, "reddit_spoiler": True}),
    )

    assert result.platform_post_id == "t3_long1"
    tool_call = next(call for call in fake.calls if call[1] == "/tools/execute/REDDIT_CREATE_REDDIT_POST")
    assert tool_call[2] == {
        "connected_account_id": "ca_abc123",
        "user_id": "brightbean-ws1",
        "arguments": {"subreddit": "Acme", "title": "Hello", "kind": "self", "text": body},
    }
    # The tool knows neither switch, so each is applied to the new post.
    assert [call[0] for call in fake.proxied()] == ["POST /api/marknsfw", "POST /api/spoiler"]
    assert all(call[1] == {"id": "t3_long1"} for call in fake.proxied())


def test_a_tool_refusal_is_permanent_and_a_tool_rate_limit_is_not(monkeypatch):
    body = "x" * (MAX_PROXY_QUERY_BYTES + 1)
    refused = FakeComposio(
        tools={"REDDIT_CREATE_REDDIT_POST": {"successful": False, "error": "SUBREDDIT_NOEXIST", "data": {}}}
    )
    limited = FakeComposio(
        tools={
            "REDDIT_CREATE_REDDIT_POST": {
                "successful": False,
                "data": {
                    "message": "Rate limited by Reddit: Take a break for 5 seconds before trying again.. "
                    "Please wait approximately 7 minute(s) and 37 second(s) before trying again."
                },
            }
        }
    )

    with pytest.raises(PublishError) as refusal:
        make(monkeypatch, refused).publish_post(TOKEN, PublishContent(title="Hello", text=body))
    with pytest.raises(RateLimitError) as limit:
        make(monkeypatch, limited).publish_post(TOKEN, PublishContent(title="Hello", text=body))

    assert refusal.value.retryable is False
    assert "SUBREDDIT_NOEXIST" in str(refusal.value)
    # The longest duration named, rounded up: never the "5 seconds".
    assert limit.value.retry_after == 7 * 60 + 60


@pytest.mark.parametrize(
    ("content", "fragment"),
    [
        (PublishContent(title="", text="Body"), "requires a post title"),
        (PublishContent(title="t" * 301, text="Body"), "limited to 300 characters"),
        (PublishContent(title="Hello", text="b" * 40001), "limited to 40000 characters"),
        (PublishContent(title="Hello", link_url="ftp://example.com/file"), "must start with http"),
        (
            PublishContent(title="Hello", media_files=["/tmp/clip.mp4"], media_urls=["u"], media_types=["video"]),
            "video posts aren't supported",
        ),
        (
            PublishContent(title="Hello", media_files=[f"/tmp/{n}.png" for n in range(21)]),
            "at most 20 images",
        ),
    ],
)
def test_unpublishable_content_is_refused_before_anything_is_sent(monkeypatch, content, fragment):
    fake = FakeComposio()

    with pytest.raises(PublishError) as excinfo:
        make(monkeypatch, fake).publish_post(TOKEN, content)

    assert fragment in str(excinfo.value)
    assert excinfo.value.retryable is False
    assert fake.calls == []


def test_reddits_reason_is_passed_on_and_not_retried(monkeypatch):
    fake = FakeComposio(
        reddit={
            "POST /api/submit": {
                "json": {
                    "errors": [["SUBMIT_VALIDATION_FLAIR_REQUIRED", "Your post must contain post flair.", "flair"]]
                }
            }
        }
    )

    with pytest.raises(PublishError) as excinfo:
        make(monkeypatch, fake).publish_post(TOKEN, PublishContent(title="Hello", text="Body"))

    assert "Your post must contain post flair." in str(excinfo.value)
    assert excinfo.value.retryable is False


def test_reddits_rate_limit_carries_its_wait(monkeypatch):
    fake = FakeComposio(
        reddit={
            "POST /api/submit": {
                "json": {
                    "errors": [["RATELIMIT", "Take a break for 9 minutes before trying again.", "ratelimit"]],
                    "ratelimit": 512.4,
                }
            }
        }
    )

    with pytest.raises(RateLimitError) as excinfo:
        make(monkeypatch, fake).publish_post(TOKEN, PublishContent(title="Hello", text="Body"))

    assert excinfo.value.retry_after == 517


@pytest.mark.parametrize(
    ("status", "fragment"),
    [(401, "Reconnect the account"), (403, "refused this action"), (404, "could not find"), (500, "API error 500")],
)
def test_an_http_error_from_reddit_keeps_its_status(monkeypatch, status, fragment):
    fake = FakeComposio(reddit={"POST /api/submit": (status, {"message": "nope"})})

    with pytest.raises(APIError) as excinfo:
        make(monkeypatch, fake).publish_post(TOKEN, PublishContent(title="Hello", text="Body"))

    assert excinfo.value.status_code == status
    assert fragment in str(excinfo.value)
    assert excinfo.value.raw_response["call"] == "POST /api/submit"


def test_an_http_429_from_reddit_is_a_rate_limit(monkeypatch):
    fake = FakeComposio(reddit={"POST /api/submit": (429, {"message": "Too Many Requests"})})

    with pytest.raises(RateLimitError):
        make(monkeypatch, fake).publish_post(TOKEN, PublishContent(title="Hello", text="Body"))


def test_a_read_blocked_at_reddits_edge_is_tried_again(monkeypatch, no_sleep):
    block_page = "<body class=theme-beta><div>blocked</div></body>"
    fake = FakeComposio(reddit={"GET /api/v1/me": [(403, block_page), (403, block_page), {"name": "acme_store"}]})

    assert make(monkeypatch, fake).reddit_username("ca_abc123") == "acme_store"
    assert len(fake.proxied()) == 3


def test_a_blocked_write_is_not_repeated(monkeypatch, no_sleep):
    fake = FakeComposio(reddit={"POST /api/submit": (403, "<body>blocked</body>")})

    with pytest.raises(APIError):
        make(monkeypatch, fake).publish_post(TOKEN, PublishContent(title="Hello", text="Body"))

    assert len(fake.proxied()) == 1


def test_a_json_403_is_a_real_refusal_and_not_retried(monkeypatch, no_sleep):
    fake = FakeComposio(reddit={"GET /api/v1/me": (403, {"message": "Forbidden", "error": 403})})

    with pytest.raises(APIError):
        make(monkeypatch, fake).reddit_username("ca_abc123")

    assert len(fake.proxied()) == 1


# ----------------------------------------------------------------------
# Not posting twice
# ----------------------------------------------------------------------


def _own_post(title, created, author="acme_store", name="t3_first"):
    return {
        "name": name,
        "title": title,
        "author": author,
        "created_utc": created,
        "permalink": "/r/Acme/comments/first/",
    }


def test_a_retry_adopts_the_post_the_first_attempt_made(monkeypatch, no_sleep):
    monkeypatch.setattr(reddit.time, "time", lambda: NOW + 300)
    cache = Cache({"reddit:submit:brightbean-1": str(NOW)})
    fake = FakeComposio(
        reddit={
            "GET /r/Acme/new": listing(
                "t3",
                _own_post("Hello", NOW + 2, author="someone_else", name="t3_theirs"),
                _own_post("Hello", NOW + 2),
            ),
            "POST /api/set_subreddit_sticky": {"json": {"errors": []}},
        }
    )

    result = make(monkeypatch, fake).publish_post(
        TOKEN,
        PublishContent(
            title="Hello",
            text="Body",
            idempotency_key="brightbean-1",
            upload_cache=cache,
            extra={"reddit_sticky": True},
        ),
    )

    assert result.platform_post_id == "t3_first"
    assert result.url == "https://www.reddit.com/r/Acme/comments/first/"
    assert result.extra["reconciled"] is True
    # Nothing was submitted, and the pin the first attempt never reached is applied.
    assert [call[0] for call in fake.proxied()] == ["GET /r/Acme/new", "POST /api/set_subreddit_sticky"]


def test_a_retry_does_not_pin_a_post_that_is_already_pinned(monkeypatch, no_sleep):
    monkeypatch.setattr(reddit.time, "time", lambda: NOW + 300)
    cache = Cache({"reddit:submit:brightbean-1": str(NOW)})
    fake = FakeComposio(reddit={"GET /r/Acme/new": listing("t3", {**_own_post("Hello", NOW + 2), "stickied": True})})

    result = make(monkeypatch, fake).publish_post(
        TOKEN,
        PublishContent(
            title="Hello",
            text="Body",
            idempotency_key="brightbean-1",
            upload_cache=cache,
            extra={"reddit_sticky": True},
        ),
    )

    assert result.platform_post_id == "t3_first"
    assert [call[0] for call in fake.proxied()] == ["GET /r/Acme/new"]


def test_a_retry_posts_when_the_first_attempt_left_nothing(monkeypatch, no_sleep):
    monkeypatch.setattr(reddit.time, "time", lambda: NOW + 300)
    cache = Cache({"reddit:submit:brightbean-1": str(NOW)})
    fake = FakeComposio(
        reddit={
            # Same title, but from long before this publish started.
            "GET /r/Acme/new": listing("t3", _own_post("Hello", NOW - 3600, name="t3_old")),
            "POST /api/submit": submitted(),
        }
    )

    result = make(monkeypatch, fake).publish_post(
        TOKEN, PublishContent(title="Hello", text="Body", idempotency_key="brightbean-1", upload_cache=cache)
    )

    assert result.platform_post_id == "t3_abc"
    assert cache["reddit:submit:brightbean-1"] == str(NOW + 300)


def test_a_quick_retry_waits_out_the_listing_lag(monkeypatch):
    clock = {"now": NOW + 1}
    monkeypatch.setattr(reddit.time, "time", lambda: clock["now"])
    monkeypatch.setattr(reddit.time, "sleep", lambda seconds: clock.__setitem__("now", clock["now"] + seconds))
    cache = Cache({"reddit:submit:brightbean-1": str(NOW)})
    empty = listing("t3")
    fake = FakeComposio(reddit={"GET /r/Acme/new": [empty, empty, listing("t3", _own_post("Hello", NOW + 1))]})

    result = make(monkeypatch, fake).publish_post(
        TOKEN, PublishContent(title="Hello", text="Body", idempotency_key="brightbean-1", upload_cache=cache)
    )

    assert result.platform_post_id == "t3_first"
    assert len(fake.proxied("GET /r/Acme/new")) == 3


def test_the_first_attempt_leaves_a_marker_and_a_refusal_clears_it(monkeypatch):
    monkeypatch.setattr(reddit.time, "time", lambda: NOW)
    cache = Cache()
    fake = FakeComposio(reddit={"POST /api/submit": (500, {"message": "boom"})})
    content = PublishContent(title="Hello", text="Body", idempotency_key="brightbean-1", upload_cache=cache)

    with pytest.raises(APIError):
        make(monkeypatch, fake).publish_post(TOKEN, content)
    # A 5xx says nothing about whether the post exists, so the marker stays.
    assert cache["reddit:submit:brightbean-1"] == str(NOW)

    fake.reddit["POST /api/submit"] = {"json": {"errors": [["NO_SELFS", "This community only allows links.", "sr"]]}}
    fake.reddit["GET /r/Acme/new"] = listing("t3")
    monkeypatch.setattr(reddit.time, "time", lambda: NOW + 300)
    with pytest.raises(PublishError):
        make(monkeypatch, fake).publish_post(TOKEN, content)
    # Reddit said no: the next attempt has nothing to look for.
    assert cache["reddit:submit:brightbean-1"] == ""


# ----------------------------------------------------------------------
# Images
# ----------------------------------------------------------------------


@pytest.fixture
def uploads(monkeypatch):
    """Skip the S3 upload; hand out one asset per file."""
    made = []

    def _upload(self, access_token, path):
        made.append(path)
        return {"asset_id": f"asset{len(made)}", "url": f"https://reddit-uploaded-media.example/asset{len(made)}"}

    monkeypatch.setattr(RedditProvider, "_upload_image", _upload)
    return made


def test_single_image_is_read_back_because_reddit_returns_no_id(monkeypatch, no_sleep, uploads):
    monkeypatch.setattr(reddit.time, "time", lambda: NOW)
    fake = FakeComposio(
        reddit={
            "POST /api/submit": {"json": {"errors": [], "data": {"websocket_url": "wss://example/asset1"}}},
            "GET /r/Acme/new": [
                listing("t3"),
                listing("t3", {**_own_post("Hello", NOW + 3, name="t3_img"), "permalink": "/r/Acme/comments/img/"}),
            ],
        }
    )

    result = make(monkeypatch, fake).publish_post(
        TOKEN,
        PublishContent(
            title="Hello",
            text="Under the image",
            media_files=["/tmp/a.png"],
            media_urls=["https://cdn.example/a.png"],
            media_types=["image"],
            link_url="https://example.com",
            extra={"reddit_spoiler": True},
        ),
    )

    assert result.platform_post_id == "t3_img"
    assert result.url == "https://www.reddit.com/r/Acme/comments/img/"
    _, query, _ = fake.proxied("POST /api/submit")[0]
    assert query["kind"] == "image"
    assert query["url"] == "https://reddit-uploaded-media.example/asset1"  # the image, not the link
    assert query["text"] == "Under the image"
    assert query["spoiler"] == "true"


def test_single_image_with_a_body_too_long_for_the_url_says_what_to_do(monkeypatch, uploads):
    fake = FakeComposio()

    with pytest.raises(PublishError) as excinfo:
        make(monkeypatch, fake).publish_post(
            TOKEN,
            PublishContent(
                title="Hello",
                text="x" * (MAX_PROXY_QUERY_BYTES + 1),
                media_files=["/tmp/a.png"],
                media_types=["image"],
            ),
        )

    assert "attach a second image" in str(excinfo.value)
    assert excinfo.value.retryable is False
    assert fake.proxied("POST /api/submit") == []


def test_an_image_post_that_never_shows_up_stays_retryable(monkeypatch, no_sleep, uploads):
    ticks = iter(range(0, 10_000, 10))
    monkeypatch.setattr(reddit.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(reddit.time, "time", lambda: NOW)
    cache = Cache()
    fake = FakeComposio(
        reddit={
            "POST /api/submit": {"json": {"errors": [], "data": {"websocket_url": "wss://example/asset1"}}},
            "GET /r/Acme/new": listing("t3"),
        }
    )

    with pytest.raises(PublishError) as excinfo:
        make(monkeypatch, fake).publish_post(
            TOKEN,
            PublishContent(
                title="Hello",
                media_files=["/tmp/a.png"],
                media_types=["image"],
                idempotency_key="brightbean-1",
                upload_cache=cache,
            ),
        )

    # Reddit accepted it: the next attempt must look for the post, not resend.
    assert excinfo.value.retryable is True
    assert cache["reddit:submit:brightbean-1"] == str(NOW)


def test_several_images_become_a_gallery_with_a_json_body(monkeypatch, uploads):
    fake = FakeComposio(
        reddit={
            "POST /api/submit_gallery_post.json": {
                "json": {"errors": [], "data": {"id": "t3_gal", "url": "https://www.reddit.com/gallery/gal"}}
            }
        }
    )

    result = make(monkeypatch, fake).publish_post(
        TOKEN,
        PublishContent(
            title="Hello",
            text="x" * 20000,
            media_files=["/tmp/a.png", "/tmp/b.png"],
            media_types=["image", "image"],
            extra={"reddit_nsfw": True, "reddit_flair_id": "flair-1"},
        ),
    )

    assert result.platform_post_id == "t3_gal"
    assert uploads == ["/tmp/a.png", "/tmp/b.png"]
    ((_, query, body),) = fake.proxied()
    assert query == {}
    assert body["items"] == [
        {"media_id": "asset1", "caption": "", "outbound_url": ""},
        {"media_id": "asset2", "caption": "", "outbound_url": ""},
    ]
    assert (body["sr"], body["title"], body["nsfw"], body["spoiler"], body["flair_id"]) == (
        "Acme",
        "Hello",
        True,
        False,
        "flair-1",
    )
    assert len(body["text"]) == 20000  # a JSON body has no URL length to respect


def test_media_that_was_not_downloaded_is_an_error_not_a_text_post(monkeypatch):
    fake = FakeComposio()

    with pytest.raises(PublishError):
        make(monkeypatch, fake).publish_post(
            TOKEN, PublishContent(title="Hello", media_urls=["https://cdn.example/a.png"], media_types=["image"])
        )

    assert fake.calls == []


def test_upload_leases_a_slot_then_posts_the_file_to_reddits_bucket(monkeypatch, no_sleep, tmp_path):
    image = tmp_path / "photo.png"
    image.write_bytes(b"\x89PNG fake")
    lease = {
        "args": {
            "action": "//reddit-uploaded-media.s3-accelerate.amazonaws.com",
            "fields": [{"name": "key", "value": "abc123"}, {"name": "policy", "value": "signed"}],
        },
        "asset": {"asset_id": "abc123"},
    }
    fake = FakeComposio(reddit={"POST /api/media/asset.json": [(403, "<body>blocked</body>"), lease]})
    sent = {}

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, data=None, files=None):
            sent.update(url=url, data=data, filename=files["file"][0], mime=files["file"][2])
            sent["bytes"] = files["file"][1].read()
            return httpx.Response(201)

    monkeypatch.setattr(reddit.httpx, "Client", Client)

    asset = make(monkeypatch, fake)._upload_image(TOKEN, str(image))

    assert asset == {
        "asset_id": "abc123",
        "url": "https://reddit-uploaded-media.s3-accelerate.amazonaws.com/abc123",
    }
    # The lease is safe to ask for twice, so the blocked first try was repeated.
    leases = fake.proxied("POST /api/media/asset.json")
    assert len(leases) == 2
    assert leases[0][1] == {"filepath": "photo.png", "mimetype": "image/png"}
    assert sent == {
        "url": "https://reddit-uploaded-media.s3-accelerate.amazonaws.com",
        "data": {"key": "abc123", "policy": "signed"},
        "filename": "photo.png",
        "mime": "image/png",
        "bytes": b"\x89PNG fake",
    }


def test_upload_refuses_a_file_type_reddit_does_not_take(monkeypatch, tmp_path):
    fake = FakeComposio()

    with pytest.raises(PublishError) as excinfo:
        make(monkeypatch, fake)._upload_image(TOKEN, str(tmp_path / "photo.webp"))

    assert excinfo.value.retryable is False
    assert fake.calls == []


# ----------------------------------------------------------------------
# Comments
# ----------------------------------------------------------------------


def _commented(name="t1_c1"):
    return {
        "json": {"errors": [], "data": {"things": [{"kind": "t1", "data": {"name": name, "permalink": "/r/x/c1/"}}]}}
    }


def test_first_comment_and_reply_use_the_same_endpoint(monkeypatch):
    fake = FakeComposio(reddit={"POST /api/comment": _commented()})
    provider = make(monkeypatch, fake)

    comment = provider.publish_comment(TOKEN, "t3_abc", " First! ")
    reply = provider.reply_to_comment(TOKEN, "t1_other", "Thanks")

    assert comment.platform_comment_id == "t1_c1"
    assert reply.platform_message_id == "t1_c1"
    first, second = fake.proxied()
    assert first[1] == {"api_type": "json", "thing_id": "t3_abc", "text": "First!", "raw_json": "1"}
    assert second[1]["thing_id"] == "t1_other"


def test_a_long_comment_goes_through_composios_tool(monkeypatch):
    text = "y" * (MAX_PROXY_QUERY_BYTES + 1)
    fake = FakeComposio(
        tools={
            "REDDIT_POST_REDDIT_COMMENT": {
                "successful": True,
                "data": {"json": {"errors": [], "data": {"things": [{"kind": "t1", "data": {"name": "t1_long"}}]}}},
            }
        }
    )

    assert make(monkeypatch, fake).publish_comment(TOKEN, "t3_abc", text).platform_comment_id == "t1_long"
    assert fake.calls[0][2]["arguments"] == {"thing_id": "t3_abc", "text": text}


@pytest.mark.parametrize("text", ["", "   ", "z" * 10001])
def test_an_empty_or_oversized_comment_is_refused(monkeypatch, text):
    fake = FakeComposio()

    with pytest.raises(PublishError) as excinfo:
        make(monkeypatch, fake).publish_comment(TOKEN, "t3_abc", text)

    assert excinfo.value.retryable is False
    assert fake.calls == []


def test_find_own_comment_matches_author_and_text(monkeypatch):
    fake = FakeComposio(
        reddit={
            # Reddit answers with a pair of listings: the post, then its comments.
            "GET /comments/abc": (
                200,
                [
                    listing("t3", {"name": "t3_abc"}),
                    listing(
                        "t1",
                        {"name": "t1_theirs", "author": "someone", "body": "First!"},
                        {"name": "t1_mine_other", "author": "acme_store", "body": "Something else"},
                        {"name": "t1_mine", "author": "Acme_Store", "body": "First! \n"},
                    ),
                ],
            )
        }
    )
    provider = make(monkeypatch, fake)

    assert provider.find_own_comment(TOKEN, "t3_abc", "First!") == "t1_mine"
    assert provider.find_own_comment(TOKEN, "t3_abc", "Never posted") is None


# ----------------------------------------------------------------------
# Inbox
# ----------------------------------------------------------------------


def _comment(name, author, created, **more):
    return {
        "name": name,
        "author": author,
        "author_fullname": f"t2_{author}",
        "body": f"body of {name}",
        "created_utc": created,
        "link_id": "t3_abc",
        "parent_id": "t3_abc",
        "permalink": f"/r/Acme/comments/abc/hello/{name[3:]}/",
        "link_permalink": "https://www.reddit.com/r/Acme/comments/abc/hello/",
        "link_title": "Hello",
        "can_mod_post": True,
        **more,
    }


def test_a_moderated_subreddit_yields_every_comment_but_our_own(monkeypatch):
    fake = FakeComposio(
        reddit={
            "GET /r/Acme/comments": listing(
                "t1",
                _comment("t1_new", "alice", NOW + 60, parent_id="t1_mine"),
                _comment("t1_mine", "acme_store", NOW + 30),
                _comment("t1_bot", "AutoModerator", NOW + 20),
                _comment("t1_gone", "[deleted]", NOW + 10),
                # Written before the newest comment we hold, seen only now (it
                # was held for moderation): still wanted.
                _comment("t1_late", "bob", NOW - 3600),
                _comment("t1_ancient", "carol", NOW - 3 * 86400),
            )
        }
    )

    messages = make(monkeypatch, fake).get_messages(TOKEN, since=datetime.fromtimestamp(NOW, tz=UTC))

    assert [m.platform_message_id for m in messages] == ["t1_new", "t1_late"]
    message = messages[0]
    assert (message.sender_id, message.sender_name, message.text, message.message_type) == (
        "t2_alice",
        "u/alice",
        "body of t1_new",
        "comment",
    )
    assert message.timestamp == datetime.fromtimestamp(NOW + 60, tz=UTC)
    assert message.extra == {
        "comment_id": "t1_new",
        "post_id": "t3_abc",
        "parent_id": "t1_mine",
        "permalink_url": "https://www.reddit.com/r/Acme/comments/abc/hello/new/",
        "post_permalink_url": "https://www.reddit.com/r/Acme/comments/abc/hello/",
        "post_title": "Hello",
        "subreddit": "Acme",
        "sender_handle": "u/alice",
        "source": "poll",
    }
    # One request: nothing but the subreddit's comment stream was read.
    assert [call[0] for call in fake.proxied()] == ["GET /r/Acme/comments"]


def test_first_poll_and_naive_since_are_both_fine(monkeypatch):
    fake = FakeComposio(reddit={"GET /r/Acme/comments": listing("t1", _comment("t1_a", "alice", NOW))})
    provider = make(monkeypatch, fake)

    assert len(provider.get_messages(TOKEN)) == 1
    naive = (datetime.fromtimestamp(NOW, tz=UTC) + timedelta(days=2, seconds=1)).replace(tzinfo=None)
    assert provider.get_messages(TOKEN, since=naive) == []
    assert len(provider.get_messages(TOKEN, since=naive - timedelta(seconds=2))) == 1


def test_elsewhere_only_replies_to_us_in_this_subreddit_are_read(monkeypatch):
    stream = listing("t1", _comment("t1_stranger", "carol", NOW + 5, can_mod_post=False))
    inbox = {
        "data": {
            "children": [
                {
                    "kind": "t1",
                    "data": {
                        "name": "t1_reply",
                        "author": "dave",
                        "body": "Nice post",
                        "created_utc": NOW + 50,
                        "was_comment": True,
                        "subreddit": "acme",
                        "parent_id": "t3_abc",
                        "link_title": "Hello",
                        "context": "/r/Acme/comments/abc/hello/reply/?context=3",
                    },
                },
                {
                    "kind": "t1",
                    "data": {
                        "name": "t1_elsewhere",
                        "author": "erin",
                        "body": "Other sub",
                        "created_utc": NOW + 40,
                        "was_comment": True,
                        "subreddit": "SBCGaming",
                        "context": "/r/SBCGaming/comments/zzz/x/elsewhere/?context=3",
                    },
                },
                {
                    "kind": "t4",
                    "data": {
                        "name": "t4_dm",
                        "author": "frank",
                        "body": "A private message",
                        "created_utc": NOW + 30,
                        "was_comment": False,
                        "subreddit": "Acme",
                    },
                },
            ]
        }
    }
    fake = FakeComposio(reddit={"GET /r/Acme/comments": stream, "GET /message/inbox": inbox})

    messages = make(monkeypatch, fake).get_messages(TOKEN)

    assert [m.platform_message_id for m in messages] == ["t1_reply"]
    assert messages[0].extra["post_id"] == "t3_abc"  # read out of the context path
    assert messages[0].extra["permalink_url"] == "https://www.reddit.com/r/Acme/comments/abc/hello/reply/"
    assert messages[0].extra["post_permalink_url"] == "https://www.reddit.com/r/Acme/comments/abc/"
    _, query, _ = fake.proxied("GET /message/inbox")[0]
    assert query["mark"] == "false"  # reading here must not mark the person's Reddit inbox read


# ----------------------------------------------------------------------
# Composio's own errors
# ----------------------------------------------------------------------


def _response(status, payload, headers=None):
    return httpx.Response(status, json=payload, headers=headers or {})


def test_no_api_key_is_a_configuration_error():
    provider = RedditProvider({"subreddit": "Acme"})

    with pytest.raises(APIError) as excinfo:
        provider.get_profile(TOKEN)

    assert "no Composio API key" in str(excinfo.value)
    assert excinfo.value.retryable is False


def test_composio_refusing_the_key_is_permanent():
    error = RedditProvider({})._error_for_response(_response(401, {"error": {"message": "Invalid API key"}}))

    assert isinstance(error, APIError)
    assert error.status_code == 401
    assert error.retryable is False
    assert "API key" in str(error)


def test_a_connection_deleted_at_composio_asks_for_a_reconnect():
    error = RedditProvider({})._error_for_response(
        _response(404, {"error": {"message": "Connected account not found"}})
    )

    assert error.status_code == 404
    assert error.retryable is False
    assert "Reconnect the account" in str(error)


def test_composio_outages_and_rate_limits_stay_retryable():
    provider = RedditProvider({})

    outage = provider._error_for_response(_response(502, {"error": {"message": "Bad gateway"}}))
    limited = provider._error_for_response(_response(429, {"error": {"message": "slow down"}}, {"Retry-After": "30"}))

    assert isinstance(outage, APIError) and outage.status_code == 502 and outage.retryable is True
    assert isinstance(limited, RateLimitError) and limited.retry_after == 30


def test_requests_carry_the_key_in_composios_header(monkeypatch):
    seen = {}

    def _request(self, method, url, **kwargs):
        seen.update(method=method, url=url, **kwargs)
        return _response(200, {"status": "ACTIVE"})

    monkeypatch.setattr(RedditProvider, "_request", _request)

    assert RedditProvider({"composio_api_key": " ak_live "}).connection_status("ca/odd id") == "ACTIVE"
    assert seen["url"] == "https://backend.composio.dev/api/v3.1/connected_accounts/ca%2Fodd%20id"
    assert seen["headers"]["x-api-key"] == "ak_live"
    assert "access_token" not in seen  # never an Authorization header: Composio holds the Reddit tokens
