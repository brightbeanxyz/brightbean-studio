"""LinkedIn inbox polling reads Company Page posts and their comments."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from providers.exceptions import APIError
from providers.linkedin import LinkedInProvider
from providers.linkedin_company import LinkedInCompanyProvider
from providers.linkedin_personal import LinkedInPersonalProvider
from providers.types import AccountProfile

ORG = "urn:li:organization:123"
ADMIN = "urn:li:person:admin"
POST = "urn:li:share:555"


def _comment(actor, text, when=1_790_000_000_000):
    return {
        "$URN": f"urn:li:comment:({POST},{text})",
        "actor": actor,
        "message": {"text": text},
        "created": {"time": when},
    }


def _company(comments, rest_comments_forbidden=False, posts=None):
    provider = LinkedInCompanyProvider({"client_id": "id", "client_secret": "secret", "organization_id": "123"})
    provider.get_profile = MagicMock(return_value=AccountProfile(platform_id="admin", name="Admin", avatar_url=None))
    calls = []
    posts = [{"id": POST}] if posts is None else posts

    def request(method, url, **kwargs):
        params = kwargs.get("params") or {}
        calls.append((url, params))
        if rest_comments_forbidden and "/rest/socialActions/" in url:
            raise APIError("forbidden", status_code=403)
        if url.endswith("/rest/posts"):
            start = params.get("start", 0)
            data = {"elements": posts[start : start + params["count"]]}
        else:
            data = {"elements": comments}
        return SimpleNamespace(json=lambda: data)

    provider._request = MagicMock(side_effect=request)
    return provider, calls


def test_company_reads_posts_authored_by_the_organization():
    provider, calls = _company([])
    provider.get_messages("token")

    assert calls[0][1]["author"] == ORG


def test_company_reads_comments_from_the_versioned_endpoint_first():
    provider, calls = _company([])
    provider.get_messages("token")

    assert "/rest/socialActions/" in calls[1][0]


def test_company_falls_back_to_v2_when_the_versioned_endpoint_is_forbidden():
    """Apps without the partner social-actions product get 403 on /rest comments."""
    provider, calls = _company([_comment("urn:li:person:customer", "Great post")], rest_comments_forbidden=True)
    messages = provider.get_messages("token")

    assert [m.text for m in messages] == ["Great post"]
    assert "/rest/socialActions/" in calls[1][0]
    assert "/v2/socialActions/" in calls[2][0]


def test_company_skips_comments_written_by_the_page():
    """The Page's own first comments must not come back as inbound messages."""
    provider, _ = _company(
        [
            _comment(ORG, "first comment we posted"),
            _comment("urn:li:person:customer", "Great post"),
        ]
    )
    messages = provider.get_messages("token")

    assert [m.text for m in messages] == ["Great post"]
    assert messages[0].message_type == "comment"


def test_company_poll_does_not_fetch_the_member_profile():
    """Nothing we post on a Page is signed by the member, so the poll needs no /v2/me.

    One request less per poll, and a /v2/me failure no longer sinks the whole poll.
    """
    provider, calls = _company([_comment(ADMIN, "an admin commenting as themselves")])
    messages = provider.get_messages("token")

    provider.get_profile.assert_not_called()
    assert [m.text for m in messages] == ["an admin commenting as themselves"]


def test_comment_id_is_the_comment_urn_on_both_endpoints():
    """/rest returns ``commentUrn`` and a bare numeric ``id`` (no ``$URN``); /v2 returns ``$URN``.

    Both must give the same platform_message_id. Otherwise a Page whose app
    moves from the /v2 fallback to /rest re-imports every comment as new, and
    a reply sends the bare number as ``parentComment``.
    """
    urn = f"urn:li:comment:({POST},7400000000000000001)"
    rest_shape = {
        "commentUrn": urn,
        "id": "7400000000000000001",
        "actor": "urn:li:person:customer",
        "message": {"text": "Great post"},
        "created": {"time": 1_790_000_000_000},
    }
    v2_shape = {"$URN": urn, **{k: v for k, v in rest_shape.items() if k != "commentUrn"}}

    rest_ids = [m.platform_message_id for m in _company([rest_shape])[0].get_messages("token")]
    v2_ids = [m.platform_message_id for m in _company([v2_shape])[0].get_messages("token")]

    assert rest_ids == v2_ids == [urn]


def test_company_without_an_organization_id_reads_nothing():
    provider = LinkedInCompanyProvider({"client_id": "id", "client_secret": "secret"})
    provider._request = MagicMock()

    assert provider.get_messages("token") == []
    provider._request.assert_not_called()


def test_personal_oidc_account_still_reads_nothing():
    provider = LinkedInPersonalProvider({"client_id": "id", "client_secret": "secret"})
    provider._request = MagicMock()

    assert provider.get_messages("token") == []
    provider._request.assert_not_called()


def _post_calls(calls):
    return [params for url, params in calls if url.endswith("/rest/posts")]


def test_routine_company_poll_reads_only_the_latest_five_posts():
    """Each post costs a comments request; the poll's price is bounded by this cap."""
    posts = [{"id": f"urn:li:share:{n}"} for n in range(60)]
    provider, calls = _company([], posts=posts)
    provider.get_messages("token")

    assert [p["count"] for p in _post_calls(calls)] == [5]
    assert len([url for url, _ in calls if "/socialActions/" in url]) == 5


def test_deep_company_poll_pages_through_every_post():
    """backfill_inbox: a comment in the window can sit on any post, not just the latest."""
    posts = [{"id": f"urn:li:share:{n}"} for n in range(60)]
    provider, calls = _company([], posts=posts)
    provider.get_messages("token", deep=True)

    assert [p.get("start", 0) for p in _post_calls(calls)] == [0, 50]
    assert len([url for url, _ in calls if "/socialActions/" in url]) == 60


def test_personal_poll_passes_the_deep_walk_through():
    provider = LinkedInPersonalProvider({"client_id": "id", "client_secret": "secret", "_oauth_mode": "cm"})
    with patch.object(LinkedInProvider, "get_messages", return_value=[]) as base:
        provider.get_messages("token", deep=True)

    assert base.call_args.kwargs["deep"] is True


def test_comment_without_a_urn_field_gets_one_from_its_thread_and_id():
    """LinkedIn: a comment's key is its ``object`` plus its ``id``; the bare id is not a valid parentComment."""
    comment = {
        "id": "7400000000000000001",
        "object": "urn:li:activity:999",
        "actor": "urn:li:person:customer",
        "message": {"text": "Great post"},
        "created": {"time": 1_790_000_000_000},
    }

    [message] = _company([comment])[0].get_messages("token")

    assert message.platform_message_id == "urn:li:comment:(urn:li:activity:999,7400000000000000001)"
