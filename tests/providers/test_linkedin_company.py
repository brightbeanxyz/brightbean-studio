"""Tests for LinkedInCompanyProvider."""

from unittest.mock import MagicMock, patch
from urllib.parse import quote

import pytest

from providers.exceptions import APIError
from providers.linkedin_company import LinkedInCompanyProvider


def _make_response(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.json = MagicMock(return_value=payload)
    return resp


class TestGetUserPages:
    @patch.object(LinkedInCompanyProvider, "_request")
    def test_resolves_logo_url_from_projection(self, mock_request):
        # `organizationalEntityAcls` with the projection used in the provider
        # returns the org URN under `organizationalTarget`, the expanded org
        # under `organizationalTarget~`, and logo media URLs under
        # `logoV2.original~.elements[0].identifiers[0].identifier`.
        mock_request.return_value = _make_response(
            {
                "elements": [
                    {
                        "organizationalTarget": "urn:li:organization:98765",
                        "organizationalTarget~": {
                            "id": 98765,
                            "localizedName": "Acme Robotics",
                            "vanityName": "acme-robotics",
                            "logoV2": {
                                "original~": {
                                    "elements": [
                                        {
                                            "identifiers": [
                                                {
                                                    "identifier": "https://media.licdn.com/dms/image/C4E03AQFM2Cu_RPHz4A/company-logo_200_200/0/example.png",
                                                }
                                            ],
                                        }
                                    ],
                                }
                            },
                        },
                    }
                ]
            }
        )

        provider = LinkedInCompanyProvider()
        pages = provider.get_user_pages("token-xyz")

        assert pages == [
            {
                "id": "98765",
                "name": "Acme Robotics",
                "handle": "acme-robotics",
                "access_token": "token-xyz",
                "picture": "https://media.licdn.com/dms/image/C4E03AQFM2Cu_RPHz4A/company-logo_200_200/0/example.png",
            }
        ]
        # Verify the projection-bearing URL is what we requested.
        args, kwargs = mock_request.call_args
        assert args[0] == "GET"
        assert "/v2/organizationalEntityAcls" in args[1]
        assert "role=ADMINISTRATOR" in args[1]
        assert "logoV2(original~:playableStreams)" in args[1]

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_picture_is_none_when_logo_missing(self, mock_request):
        # Org with no logoV2 set at all (newly created page without a logo).
        mock_request.return_value = _make_response(
            {
                "elements": [
                    {
                        "organizationalTarget": "urn:li:organization:11111",
                        "organizationalTarget~": {
                            "id": 11111,
                            "localizedName": "No Logo Co",
                            "vanityName": "no-logo",
                        },
                    }
                ]
            }
        )

        provider = LinkedInCompanyProvider()
        pages = provider.get_user_pages("token")

        assert len(pages) == 1
        assert pages[0]["picture"] is None
        assert pages[0]["id"] == "11111"
        assert pages[0]["name"] == "No Logo Co"

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_picture_is_none_when_logo_elements_empty(self, mock_request):
        # logoV2 present but elements list is empty.
        mock_request.return_value = _make_response(
            {
                "elements": [
                    {
                        "organizationalTarget": "urn:li:organization:22222",
                        "organizationalTarget~": {
                            "id": 22222,
                            "localizedName": "Empty Elements Co",
                            "vanityName": "empty-elements",
                            "logoV2": {"original~": {"elements": []}},
                        },
                    }
                ]
            }
        )

        provider = LinkedInCompanyProvider()
        pages = provider.get_user_pages("token")

        assert pages[0]["picture"] is None

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_returns_empty_list_when_no_orgs(self, mock_request):
        # User administers no organizations.
        mock_request.return_value = _make_response({"elements": []})

        provider = LinkedInCompanyProvider()
        pages = provider.get_user_pages("token")

        assert pages == []

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_id_falls_back_to_expanded_when_urn_missing(self, mock_request):
        # Defensive: if `organizationalTarget` URN is missing but the expanded
        # block carries an `id`, fall back to that.
        mock_request.return_value = _make_response(
            {
                "elements": [
                    {
                        "organizationalTarget~": {
                            "id": 33333,
                            "localizedName": "Fallback Co",
                            "vanityName": "fallback",
                        },
                    }
                ]
            }
        )

        provider = LinkedInCompanyProvider()
        pages = provider.get_user_pages("token")

        assert pages[0]["id"] == "33333"


POST_URN = "urn:li:share:7400000000000000000"
POST_PATH = "urn%3Ali%3Ashare%3A7400000000000000000"
PAGE_URN = "urn:li:organization:98765"


def _comment_response(comment_urn: str) -> MagicMock:
    resp = _make_response({"id": "7400000000000000001"})
    resp.headers = {"x-restli-id": comment_urn}
    return resp


class TestCompanyPageComments:
    @patch.object(LinkedInCompanyProvider, "_request")
    def test_first_comment_is_posted_as_the_page(self, mock_request):
        comment_urn = f"urn:li:comment:({POST_URN},7400000000000000001)"
        mock_request.side_effect = [
            _make_response({"author": PAGE_URN}),
            _comment_response(comment_urn),
        ]

        result = LinkedInCompanyProvider().publish_comment("token-xyz", POST_URN, "Read the guide")

        assert result.platform_comment_id == comment_urn
        lookup, comment = mock_request.call_args_list
        assert lookup.args[:2] == ("GET", f"https://api.linkedin.com/rest/posts/{POST_PATH}")
        assert comment.args[:2] == (
            "POST",
            f"https://api.linkedin.com/v2/socialActions/{POST_PATH}/comments",
        )
        assert comment.kwargs["headers"] == {"X-Restli-Protocol-Version": "2.0.0"}
        assert comment.kwargs["json"] == {
            "actor": PAGE_URN,
            "object": POST_URN,
            "message": {"text": "Read the guide"},
        }

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_a_member_post_is_refused_before_commenting(self, mock_request):
        mock_request.return_value = _make_response({"author": "urn:li:person:abc"})

        with pytest.raises(APIError) as excinfo:
            LinkedInCompanyProvider().publish_comment("token-xyz", POST_URN, "Read the guide")

        assert mock_request.call_count == 1
        # The post's author will not change on a retry; without this the
        # first-comment engine treats a status-less APIError as transient and
        # schedules its whole retry ladder to fail identically.
        assert excinfo.value.retryable is False

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_a_reply_is_threaded_under_its_comment_as_the_page(self, mock_request):
        parent = f"urn:li:comment:({POST_URN},7400000000000000001)"
        reply_urn = f"urn:li:comment:({POST_URN},7400000000000000002)"
        mock_request.side_effect = [
            _make_response({"author": PAGE_URN}),
            _comment_response(reply_urn),
        ]

        result = LinkedInCompanyProvider().reply_to_message(
            "token-xyz", parent, "Thanks!", extra={"post_urn": POST_URN}
        )

        assert result.platform_message_id == reply_urn
        assert mock_request.call_args.kwargs["json"] == {
            "actor": PAGE_URN,
            "object": POST_URN,
            "message": {"text": "Thanks!"},
            "parentComment": parent,
        }
        # LinkedIn's Comments API creates a nested comment on the parent
        # comment's own socialActions edge, not on the post's.
        assert mock_request.call_args.args[:2] == (
            "POST",
            f"https://api.linkedin.com/v2/socialActions/{quote(parent, safe='')}/comments",
        )
        # The author lookup still reads the post, not the comment.
        assert mock_request.call_args_list[0].args[1] == f"https://api.linkedin.com/rest/posts/{POST_PATH}"

    @pytest.mark.parametrize(
        "comment",
        [
            {"commentUrn": "urn:li:comment:(urn:li:activity:999,7400000000000000001)"},
            {"$URN": "urn:li:comment:(urn:li:activity:999,7400000000000000001)"},
            {"object": "urn:li:activity:999", "id": "7400000000000000001"},
        ],
    )
    @patch.object(LinkedInCompanyProvider, "_request")
    def test_a_reply_to_a_bare_comment_id_resolves_its_urn_and_nests_under_it(self, mock_request, comment):
        """A bare id is not a valid parentComment, and the post's edge would not thread the reply.

        The URN is keyed on the comment's thread (an activity), not the share
        the inbox stores, so it is read from LinkedIn rather than built.
        """
        parent = "urn:li:comment:(urn:li:activity:999,7400000000000000001)"
        mock_request.side_effect = [
            _make_response({"author": PAGE_URN}),
            _make_response(comment),
            _comment_response("urn:li:comment:(urn:li:activity:999,2)"),
        ]

        LinkedInCompanyProvider().reply_to_message(
            "token-xyz", "7400000000000000001", "Thanks!", extra={"post_urn": POST_URN}
        )

        lookup = mock_request.call_args_list[1]
        assert lookup.args == (
            "GET",
            f"https://api.linkedin.com/v2/socialActions/{POST_PATH}/comments/7400000000000000001",
        )
        assert mock_request.call_args.args[1] == (
            f"https://api.linkedin.com/v2/socialActions/{quote(parent, safe='')}/comments"
        )
        assert mock_request.call_args.kwargs["json"]["parentComment"] == parent

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_a_bare_comment_id_without_a_resolvable_urn_is_not_sent(self, mock_request):
        mock_request.side_effect = [_make_response({"author": PAGE_URN}), _make_response({})]

        with pytest.raises(APIError) as excinfo:
            LinkedInCompanyProvider().reply_to_message(
                "token-xyz", "7400000000000000001", "Thanks!", extra={"post_urn": POST_URN}
            )

        assert mock_request.call_count == 2
        assert excinfo.value.retryable is False

    @patch.object(LinkedInCompanyProvider, "get_profile")
    @patch.object(LinkedInCompanyProvider, "_request")
    def test_a_reply_on_the_members_own_post_is_sent_as_the_member(self, mock_request, mock_profile):
        """A Company connection's poll can import the member's posts; refusing their replies broke them."""
        mock_profile.return_value = MagicMock(platform_id="abc")
        parent = f"urn:li:comment:({POST_URN},7400000000000000001)"
        mock_request.side_effect = [
            _make_response({"author": "urn:li:person:abc"}),
            _comment_response(f"urn:li:comment:({POST_URN},2)"),
        ]

        LinkedInCompanyProvider().reply_to_message("token-xyz", parent, "Thanks!", extra={"post_urn": POST_URN})

        reply = mock_request.call_args
        assert reply.args[:2] == ("POST", f"https://api.linkedin.com/rest/socialActions/{POST_PATH}/comments")
        assert reply.kwargs["json"]["actor"] == "urn:li:person:abc"
        assert reply.kwargs["json"]["parentComment"] == parent

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_a_reply_without_its_post_is_refused(self, mock_request):
        with pytest.raises(APIError):
            LinkedInCompanyProvider().reply_to_message("token-xyz", "urn:li:comment:(x,1)", "Thanks!")

        mock_request.assert_not_called()


STATS_URL = "https://api.linkedin.com/rest/organizationalEntityShareStatistics"


def _stats_response(stats: dict) -> MagicMock:
    return _make_response(
        {"elements": [{"organizationalEntity": "urn:li:organization:98765", "totalShareStatistics": stats}]}
    )


class TestGetPostMetrics:
    @patch.object(LinkedInCompanyProvider, "_request")
    def test_a_ugc_post_is_asked_for_under_ugc_posts_for_its_page(self, mock_request):
        """LinkedIn refuses ``shares[0]`` with no organization (400 QUERY_PARAM_NOT_ALLOWED)."""
        mock_request.return_value = _stats_response({"impressionCount": 2})

        LinkedInCompanyProvider({"organization_id": "98765"}).get_post_metrics("token-xyz", "urn:li:ugcPost:111")

        url = mock_request.call_args.args[1]
        assert url == (
            f"{STATS_URL}?q=organizationalEntity"
            f"&organizationalEntity={quote('urn:li:organization:98765', safe='')}"
            f"&ugcPosts=List({quote('urn:li:ugcPost:111', safe='')})"
        )
        assert "params" not in mock_request.call_args.kwargs

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_a_share_is_asked_for_under_shares(self, mock_request):
        mock_request.return_value = _stats_response({})

        LinkedInCompanyProvider({"organization_id": "98765"}).get_post_metrics("token-xyz", "urn:li:share:222")

        assert mock_request.call_args.args[1].endswith(f"&shares=List({quote('urn:li:share:222', safe='')})")

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_counts_are_mapped_and_engagements_add_up_the_actions(self, mock_request):
        mock_request.return_value = _stats_response(
            {
                "impressionCount": 4562,
                "uniqueImpressionsCount": 3101,
                "likeCount": 65,
                "commentCount": 43,
                "shareCount": 2,
                "clickCount": 97,
                "engagement": 0.045,
            }
        )

        metrics = LinkedInCompanyProvider({"organization_id": "98765"}).get_post_metrics(
            "token-xyz", "urn:li:ugcPost:111"
        )

        assert (metrics.impressions, metrics.reach) == (4562, 3101)
        assert (metrics.likes, metrics.comments, metrics.shares, metrics.clicks) == (65, 43, 2, 97)
        assert metrics.engagements == 65 + 43 + 2 + 97

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_without_an_organization_id_the_page_is_read_from_the_post(self, mock_request):
        mock_request.side_effect = [
            _make_response({"author": "urn:li:organization:98765"}),
            _stats_response({"impressionCount": 1}),
        ]

        metrics = LinkedInCompanyProvider().get_post_metrics("token-xyz", "urn:li:ugcPost:111")

        assert metrics.impressions == 1
        assert quote("urn:li:organization:98765", safe="") in mock_request.call_args.args[1]

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_a_member_post_is_refused_without_asking_for_stats(self, mock_request):
        mock_request.return_value = _make_response({"author": "urn:li:person:abc"})

        with pytest.raises(APIError) as excinfo:
            LinkedInCompanyProvider().get_post_metrics("token-xyz", "urn:li:ugcPost:111")

        assert mock_request.call_count == 1
        assert excinfo.value.retryable is False

    @patch.object(LinkedInCompanyProvider, "_request")
    def test_no_elements_returns_empty_metrics(self, mock_request):
        mock_request.return_value = _make_response({"elements": []})

        metrics = LinkedInCompanyProvider({"organization_id": "98765"}).get_post_metrics(
            "token-xyz", "urn:li:ugcPost:111"
        )

        assert metrics.impressions == 0
        assert metrics.extra == {"raw": {"elements": []}}
