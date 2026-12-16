"""LinkedIn provider variant for Company Page posting.

Lists organizations the authenticated member administers, lets the user
pick one, and publishes to that Company Page via the organization URN.
"""

from __future__ import annotations

import logging

from .exceptions import APIError
from .linkedin import API_BASE, LINKEDIN_HEADERS, LinkedInProvider, _encode_urn
from .types import CommentResult, ReplyResult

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
    def _page_actor(self, access_token: str, post_urn: str) -> str:
        resp = self._request(
            "GET",
            f"{API_BASE}/rest/posts/{_encode_urn(post_urn)}",
            access_token=access_token,
            headers=LINKEDIN_HEADERS,
        )
        author = resp.json().get("author", "")
        if not author.startswith("urn:li:organization:"):
            raise APIError(
                f"LinkedIn post {post_urn} is not a Company Page post",
                platform=self.platform_name,
                # The post's author will not change between attempts.
                retryable=False,
            )
        return author

    # The unversioned v2 comments endpoint: the versioned /rest/ one also needs
    # the Community Management API product (403 partnerApiSocialActions.CREATE),
    # while this one accepts w_organization_social alone.
    #
    # ``target`` is the socialActions edge the comment is created on: the post
    # for a top-level comment, the parent comment for a reply (LinkedIn's
    # Comments API nests a reply on its parent's edge, with ``object`` still
    # naming the post).
    def _comment(self, access_token: str, post_urn: str, body: dict, *, target: str = "") -> tuple[str, dict]:
        resp = self._request(
            "POST",
            f"{API_BASE}/v2/socialActions/{_encode_urn(target or post_urn)}/comments",
            access_token=access_token,
            headers={"X-Restli-Protocol-Version": "2.0.0"},
            json={"actor": self._page_actor(access_token, post_urn), "object": post_urn, **body},
        )
        data = resp.json()
        return resp.headers.get("x-restli-id", data.get("id", "")), data

    def publish_comment(self, access_token: str, post_id: str, text: str) -> CommentResult:
        urn, data = self._comment(access_token, post_id, {"message": {"text": text}})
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
        urn, data = self._comment(
            access_token,
            post_urn,
            {"message": {"text": text}, "parentComment": message_id},
            # A bare numeric id is not an addressable edge; the post's is.
            target=message_id if message_id.startswith("urn:li:comment:") else "",
        )
        return ReplyResult(platform_message_id=urn, extra=data)
