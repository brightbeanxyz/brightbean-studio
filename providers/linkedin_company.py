"""LinkedIn provider variant for Company Page posting.

Lists organizations the authenticated member administers, lets the user
pick one, and publishes to that Company Page via the organization URN.
"""

from __future__ import annotations

import logging

from .exceptions import APIError
from .linkedin import API_BASE, LINKEDIN_HEADERS, LinkedInProvider, _encode_urn
from .types import CommentResult, PostMetrics, ReplyResult

logger = logging.getLogger(__name__)


class LinkedInCompanyProvider(LinkedInProvider):
    """LinkedIn provider scoped to Company Page posting."""

    @property
    def platform_name(self) -> str:
        return "LinkedIn (Company Page)"

    @property
    def required_scopes(self) -> list[str]:
        return [
            "r_basicprofile",
            "w_member_social",
            "w_organization_social",
            "r_organization_social",
            "rw_organization_admin",
        ]

    def _inbox_author_urn(self, access_token: str) -> str | None:
        # A Company Page's posts are authored by the organization. Asking for
        # the member's posts with a Page token fails with HTTP 400.
        org_id = self.credentials.get("organization_id")
        return f"urn:li:organization:{org_id}" if org_id else None

    # A routine Page poll reads comments on the 5 latest posts only: with the
    # posts list and the /rest probe below that is at most 7 requests, which
    # INBOX_PLATFORM_MIN_POLL_SECONDS["linkedin_company"] budgets against
    # LinkedIn's daily limits. ``backfill_inbox`` still walks every post.
    _inbox_posts_per_poll = 5

    # Set once the versioned comments endpoint answered 403 for this app.
    _legacy_comments = False

    def _inbox_comments_page(self, access_token: str, post_urn: str, start: int):
        # The versioned /rest comments endpoint answers 403 for apps that lack the
        # partner social-actions product. The /v2 endpoint returns the same data,
        # so fall back to it and stay on it for the rest of this poll.
        if not self._legacy_comments:
            try:
                return super()._inbox_comments_page(access_token, post_urn, start)
            except APIError as exc:
                if exc.status_code != 403:
                    raise
                self._legacy_comments = True
        return self._request(
            "GET",
            f"{API_BASE}/v2/socialActions/{_encode_urn(post_urn)}/comments",
            access_token=access_token,
            headers=LINKEDIN_HEADERS,
            params={"start": start, "count": 100},
        )

    def _inbox_own_actors(self, access_token: str, author: str) -> set[str]:
        # The Page itself. Nothing we post on a Page is signed by the member who
        # connected it (LinkedIn refuses a member comment on an organization's
        # post with 403), so no /v2/me lookup: it would cost a request on every
        # poll and fail the whole poll whenever that endpoint does.
        return {author}

    def get_user_pages(self, access_token: str) -> list[dict]:
        resp = self._request(
            "GET",
            f"{API_BASE}/v2/organizationalEntityAcls"
            "?q=roleAssignee&role=ADMINISTRATOR"
            "&projection=(elements*(organizationalTarget~(id,localizedName,vanityName,logoV2(original~:playableStreams))))",
            access_token=access_token,
            headers=LINKEDIN_HEADERS,
        )
        data = resp.json()
        pages: list[dict] = []
        for element in data.get("elements", []):
            org = element.get("organizationalTarget~", {})
            org_urn = element.get("organizationalTarget", "")
            org_id = org_urn.split(":")[-1] if org_urn else org.get("id", "")
            logo_url = None
            logo = org.get("logoV2", {}).get("original~", {})
            elements = logo.get("elements", [])
            if elements:
                identifiers = elements[0].get("identifiers", [])
                if identifiers:
                    logo_url = identifiers[0].get("identifier")
            pages.append(
                {
                    "id": str(org_id),
                    "name": org.get("localizedName", ""),
                    "handle": org.get("vanityName", ""),
                    "access_token": access_token,
                    "picture": logo_url,
                }
            )
        return pages

    # A Company Page comments as the page. The base class comments as the
    # signed-in member, which LinkedIn refuses on an organization's post
    # (403 partnerApiSocialActions.CREATE). The page is the post's own author,
    # which w_organization_social lets the app act as.
    def _post_author(self, access_token: str, post_urn: str) -> str:
        resp = self._request(
            "GET",
            f"{API_BASE}/rest/posts/{_encode_urn(post_urn)}",
            access_token=access_token,
            headers=LINKEDIN_HEADERS,
        )
        return resp.json().get("author", "")

    # organizationalEntityShareStatistics answers only for an organization and
    # files a post under the list its URN belongs to: a ugcPost under
    # ``ugcPosts``, a share under ``shares``. The base class sent every URN as
    # ``shares[0]`` with no organization, which LinkedIn refuses with
    # 400 QUERY_PARAM_NOT_ALLOWED, so a Page's posts never got stats.
    def get_post_metrics(self, access_token: str, post_id: str) -> PostMetrics:
        org_id = self.credentials.get("organization_id")
        org_urn = f"urn:li:organization:{org_id}" if org_id else self._post_author(access_token, post_id)
        if not org_urn.startswith("urn:li:organization:"):
            raise APIError(
                f"LinkedIn post {post_id} is not a Company Page post",
                platform=self.platform_name,
                retryable=False,
            )
        post_list = "ugcPosts" if post_id.startswith("urn:li:ugcPost:") else "shares"
        # Rest.li 2.0 wants List(...) literal and the URNs inside it encoded;
        # httpx's params would encode the parentheses too, so build the query.
        query = (
            f"q=organizationalEntity&organizationalEntity={_encode_urn(org_urn)}"
            f"&{post_list}=List({_encode_urn(post_id)})"
        )
        resp = self._request(
            "GET",
            f"{API_BASE}/rest/organizationalEntityShareStatistics?{query}",
            access_token=access_token,
            headers=LINKEDIN_HEADERS,
        )
        data = resp.json()
        elements = data.get("elements", [])
        if not elements:
            return PostMetrics(extra={"raw": data})

        stats = elements[0].get("totalShareStatistics", {})
        likes = stats.get("likeCount", 0)
        comments = stats.get("commentCount", 0)
        shares = stats.get("shareCount", 0)
        clicks = stats.get("clickCount", 0)
        return PostMetrics(
            impressions=stats.get("impressionCount", 0),
            reach=stats.get("uniqueImpressionsCount", 0),
            # LinkedIn gives engagement only as a rate; count the actions.
            engagements=likes + comments + shares + clicks,
            likes=likes,
            comments=comments,
            shares=shares,
            clicks=clicks,
            extra={"raw_statistics": stats},
        )

    def _page_actor(self, author: str, post_urn: str) -> str:
        if not author.startswith("urn:li:organization:"):
            raise APIError(
                f"LinkedIn post {post_urn} is not a Company Page post",
                platform=self.platform_name,
                # The post's author will not change between attempts.
                retryable=False,
            )
        return author

    # A bare numeric comment id (stored when LinkedIn's response carried no
    # URN) is neither a valid ``parentComment`` nor an addressable edge, and
    # its URN cannot be built from the post: LinkedIn keys a comment on its
    # thread (an activity URN, not the share/ugcPost id the inbox stores) plus
    # its id. Read the comment once and take its URN from the response.
    def _comment_urn(self, access_token: str, post_urn: str, comment_id: str) -> str:
        resp = self._request(
            "GET",
            f"{API_BASE}/v2/socialActions/{_encode_urn(post_urn)}/comments/{_encode_urn(comment_id)}",
            access_token=access_token,
            headers={"X-Restli-Protocol-Version": "2.0.0"},
        )
        data = resp.json()
        thread = data.get("object", "")
        urn = (
            data.get("commentUrn") or data.get("$URN") or (f"urn:li:comment:({thread},{comment_id})" if thread else "")
        )
        if not urn:
            raise APIError(
                f"LinkedIn comment {comment_id} on {post_urn} has no comment URN to reply under",
                platform=self.platform_name,
                retryable=False,
            )
        return urn

    # The unversioned v2 comments endpoint: the versioned /rest/ one also needs
    # the Community Management API product (403 partnerApiSocialActions.CREATE),
    # while this one accepts w_organization_social alone.
    #
    # ``target`` is the socialActions edge the comment is created on: the post
    # for a top-level comment, the parent comment for a reply (LinkedIn's
    # Comments API nests a reply on its parent's edge, with ``object`` still
    # naming the post).
    def _comment(
        self, access_token: str, post_urn: str, body: dict, *, actor: str, target: str = ""
    ) -> tuple[str, dict]:
        resp = self._request(
            "POST",
            f"{API_BASE}/v2/socialActions/{_encode_urn(target or post_urn)}/comments",
            access_token=access_token,
            headers={"X-Restli-Protocol-Version": "2.0.0"},
            json={"actor": actor, "object": post_urn, **body},
        )
        data = resp.json()
        return resp.headers.get("x-restli-id", data.get("id", "")), data

    def publish_comment(self, access_token: str, post_id: str, text: str) -> CommentResult:
        actor = self._page_actor(self._post_author(access_token, post_id), post_id)
        urn, data = self._comment(access_token, post_id, {"message": {"text": text}}, actor=actor)
        return CommentResult(platform_comment_id=urn, extra=data)

    def reply_to_message(
        self,
        access_token: str,
        message_id: str,
        text: str,
        extra: dict | None = None,
        *,
        human_agent: bool = False,
    ) -> ReplyResult:
        post_urn = (extra or {}).get("post_urn", "")
        if not post_urn:
            raise APIError(
                "post_urn required in extra for LinkedIn reply",
                platform=self.platform_name,
            )
        author = self._post_author(access_token, post_urn)
        if author.startswith("urn:li:person:"):
            # A comment on the connected member's own post, which a Company
            # connection's poll can import. The member is the one to answer,
            # as before Page replies existed.
            return super().reply_to_message(access_token, message_id, text, extra, human_agent=human_agent)
        actor = self._page_actor(author, post_urn)
        parent = (
            message_id
            if message_id.startswith("urn:li:comment:")
            else self._comment_urn(access_token, post_urn, message_id)
        )
        urn, data = self._comment(
            access_token,
            post_urn,
            {"message": {"text": text}, "parentComment": parent},
            actor=actor,
            target=parent,
        )
        return ReplyResult(platform_message_id=urn, extra=data)
