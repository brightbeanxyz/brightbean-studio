"""Instagram Graph API provider implementation.

Instagram's API is accessed through the Facebook Graph API. Authentication
uses the Facebook OAuth flow with Instagram-specific scopes.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from urllib.parse import urlencode

from .base import SocialProvider
from .exceptions import APIError, MessagingError, OAuthError, ProviderError, PublishError, WebhookChannelError
from .instagram_publish import ai_disclosure_fields, collaborator_fields, reel_cover_fields
from .meta_accounts import fetch_me_accounts, page_can_publish
from .meta_comments import (
    delete_instagram_comment,
    fetch_instagram_comments,
    find_own_instagram_comment,
    resolve_comment_reply_target,
    set_instagram_comment_hidden,
)
from .meta_insights import fetch_insights_safe
from .meta_messaging import (
    InstagramMessageBatch,
    build_send_payload,
    enabled,
    fetch_instagram_page_messages,
    merge_page_message_subscription,
    meta_subscription_needs_reconnect,
    require_message_id,
    resolve_recipient_id,
    validate_instagram_text,
)
from .meta_oauth import facebook_login_params
from .types import (
    AccountMetrics,
    AccountProfile,
    AuthType,
    CommentResult,
    InboxMessage,
    MediaType,
    OAuthTokens,
    PostMetrics,
    PostType,
    PublishContent,
    PublishResult,
    RateLimitConfig,
    ReplyResult,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://graph.facebook.com/v25.0"
OAUTH_URL = "https://www.facebook.com/v25.0/dialog/oauth"
TOKEN_URL = f"{BASE_URL}/oauth/access_token"
# Subscribed on the Instagram user, NOT on the linked Facebook Page. These are
# fields of Meta's *Instagram* webhook object; a Page accepts only its own
# ({feed, mention, messages, ...}) and answers anything else with
# "(#100) Param subscribed_fields[0] must be one of {...}". Sending them to the
# Page is what left every Instagram inbox deaf to comments.
#
# Messaging is subscribed separately on the linked Page. Its field list must
# be merged so connecting Instagram never removes Facebook's feed/mention fields.
INSTAGRAM_WEBHOOK_FIELDS = ["comments", "mentions"]
INSTAGRAM_ACCOUNT_INSIGHTS = [
    "reach",
    "views",
    "accounts_engaged",
    "total_interactions",
]
INSTAGRAM_MEDIA_INSIGHTS = [
    "reach",
    "views",
    "likes",
    "comments",
    "saved",
    "shares",
    "total_interactions",
]
INSTAGRAM_MEDIA_FIELDS = [
    "id",
    "caption",
    "media_type",
    "media_product_type",
    "media_url",
    "thumbnail_url",
    "permalink",
    "timestamp",
    "like_count",
    "comments_count",
]

# Polling settings for container status checks
CONTAINER_POLL_INTERVAL = 2  # seconds
CONTAINER_POLL_TIMEOUT = 120  # seconds


class InstagramProvider(SocialProvider):
    """Instagram Graph API provider (via Facebook Graph API v25.0)."""

    # Publishes from hosted URLs only — the platform fetches the media
    # itself, so ``PublishContent.media_files`` is never read and the engine
    # can skip downloading the asset to local disk entirely.
    needs_local_media = False

    def __init__(self, credentials: dict | None = None):
        creds = dict(credentials or {})
        # Normalize: accept app_id/app_secret as aliases for client_id/client_secret
        if "app_id" in creds and "client_id" not in creds:
            creds["client_id"] = creds.pop("app_id")
        if "app_secret" in creds and "client_secret" not in creds:
            creds["client_secret"] = creds.pop("app_secret")
        super().__init__(creds)

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    @property
    def platform_name(self) -> str:
        return "Instagram"

    @property
    def auth_type(self) -> AuthType:
        return AuthType.OAUTH2

    @property
    def max_caption_length(self) -> int:
        return 2200

    @property
    def supported_post_types(self) -> list[PostType]:
        # VIDEO is accepted (and published as a Reel) even though Instagram has
        # no standalone feed video, because an explicit post_type hint can still
        # deliver it.
        return [PostType.IMAGE, PostType.VIDEO, PostType.CAROUSEL, PostType.REEL, PostType.STORY]

    @property
    def supported_media_types(self) -> list[MediaType]:
        return [MediaType.JPEG, MediaType.PNG, MediaType.GIF, MediaType.MP4, MediaType.MOV]

    @property
    def required_scopes(self) -> list[str]:
        return [
            "instagram_basic",
            "instagram_content_publish",
            "instagram_manage_comments",
            "instagram_manage_insights",
            "instagram_manage_messages",
            "pages_show_list",
            "pages_read_engagement",
            "pages_manage_metadata",
        ]

    @property
    def dm_oauth_scopes_enabled(self) -> bool:
        return enabled(self.credentials.get("dm_oauth_scopes_enabled", True))

    @property
    def oauth_scopes(self) -> list[str]:
        """Request messaging by default unless the deployment opts out.

        Keep required_scopes complete: grant readback and existing DM access
        must continue to depend on the token, not this permission-request setting.
        """
        return [
            scope
            for scope in self.required_scopes
            if scope != "instagram_manage_messages" or self.dm_oauth_scopes_enabled
        ]

    @property
    def rate_limits(self) -> RateLimitConfig:
        return RateLimitConfig(
            requests_per_hour=200,
            requests_per_day=5000,
            publish_per_day=100,
            extra={"published_posts_per_24h": 100},
        )

    # ------------------------------------------------------------------
    # OAuth (uses Facebook OAuth flow)
    # ------------------------------------------------------------------

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        params = facebook_login_params(
            client_id=self.credentials["client_id"],
            redirect_uri=redirect_uri,
            state=state,
            scopes=self.oauth_scopes,
            config_id=str(self.credentials.get("config_id") or "").strip(),
        )
        return f"{OAUTH_URL}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        resp = self._request(
            "POST",
            TOKEN_URL,
            params={
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
            },
        )
        data = resp.json()
        if "access_token" not in data:
            raise OAuthError(
                "Instagram token exchange failed",
                platform=self.platform_name,
                raw_response=data,
            )
        return OAuthTokens(
            access_token=data["access_token"],
            expires_in=data.get("expires_in"),
            token_type=data.get("token_type", "Bearer"),
            raw_response=data,
        )

    def refresh_token(self, short_lived_token: str) -> OAuthTokens:
        """Exchange short-lived token for a long-lived one (same as Facebook)."""
        resp = self._request(
            "GET",
            f"{BASE_URL}/oauth/access_token",
            params={
                "grant_type": "fb_exchange_token",
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
                "fb_exchange_token": short_lived_token,
            },
        )
        data = resp.json()
        if "access_token" not in data:
            raise OAuthError(
                "Instagram long-lived token exchange failed",
                platform=self.platform_name,
                raw_response=data,
            )
        return OAuthTokens(
            access_token=data["access_token"],
            expires_in=data.get("expires_in"),
            token_type=data.get("token_type", "Bearer"),
            raw_response=data,
        )

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------

    def get_profile(self, access_token: str) -> AccountProfile:
        ig_user_id = self._get_ig_user_id(access_token)
        resp = self._request(
            "GET",
            f"{BASE_URL}/{ig_user_id}",
            access_token=access_token,
            params={"fields": "id,username,name,profile_picture_url,followers_count,media_count"},
        )
        data = resp.json()
        return AccountProfile(
            platform_id=data["id"],
            name=data.get("name", ""),
            handle=data.get("username"),
            avatar_url=data.get("profile_picture_url"),
            follower_count=data.get("followers_count", 0),
            extra=data,
        )

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------

    def get_user_pages(self, access_token: str) -> list[dict]:
        """Fetch linked Instagram Business accounts for Facebook-login OAuth.

        The user authenticates through Facebook, but the connected account in
        Brightbean should be the Instagram Business account selected from the
        Facebook Pages the user manages.
        """
        raw_pages = fetch_me_accounts(
            self,
            access_token=access_token,
            base_url=BASE_URL,
            fields=(
                "id,name,access_token,category,picture,tasks,"
                "instagram_business_account{id,username,name,profile_picture_url,followers_count,media_count}"
            ),
            error_message="Failed to fetch Instagram accounts",
        )

        accounts: list[dict] = []
        for page in raw_pages:
            ig_account = page.get("instagram_business_account")
            if not ig_account:
                continue

            picture_url = ig_account.get("profile_picture_url")
            if not picture_url and "picture" in page and "data" in page["picture"]:
                picture_url = page["picture"]["data"].get("url")

            username = ig_account.get("username", "")
            name = ig_account.get("name") or username or page.get("name", "")
            account = {
                "id": str(ig_account["id"]),
                "name": name,
                "handle": username,
                "category": page.get("category", ""),
                "picture": picture_url,
                "followers_count": ig_account.get("followers_count", 0),
                "page_id": page.get("id"),
                "page_name": page.get("name", ""),
                "tasks": page.get("tasks") or [],
                "can_publish": page_can_publish(page),
                "can_message": "MESSAGING" in page["tasks"] if "tasks" in page else None,
            }
            page_token = page.get("access_token")
            if page_token:
                account["access_token"] = page_token
            accounts.append(account)
        return accounts

    # ------------------------------------------------------------------
    # Publishing (two-step container flow)
    # ------------------------------------------------------------------

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        if not content.media_urls:
            raise PublishError(
                "Instagram requires at least one media item",
                platform=self.platform_name,
                retryable=False,
            )

        ig_user_id = content.extra.get("ig_user_id") or self._get_ig_user_id(access_token)

        # A carousel needs 2-10 children; with a single item Meta rejects the
        # parent container, so publish it as an ordinary single post instead.
        if content.post_type == PostType.CAROUSEL and len(content.media_urls) > 1:
            return self._publish_carousel(access_token, ig_user_id, content)
        return self._publish_single(access_token, ig_user_id, content)

    def _publish_single(self, access_token: str, ig_user_id: str, content: PublishContent) -> PublishResult:
        """Publish a single image, reel, or story."""
        payload: dict = {}

        # A Story shows no caption, so only feed posts and Reels carry one.
        if content.text and content.post_type != PostType.STORY:
            payload["caption"] = content.text

        # Route on what the asset *is*, not only on which post types name a
        # video: any post type carrying a video has to reach a video field, or
        # the .mp4 goes out as image_url and Instagram rejects it with "The
        # image format is not supported" (36001).
        url = content.media_urls[0]
        is_video = content.is_video(0)

        if content.post_type == PostType.STORY:
            payload["media_type"] = "STORIES"
            payload["video_url" if is_video else "image_url"] = url
        elif is_video or content.post_type in (PostType.REEL, PostType.VIDEO):
            # Instagram has no standalone feed video: a single video is
            # published as a Reel. This also catches a lone video that arrived
            # under some other post type — PostType.VIDEO (the engine's
            # fallback for one video asset) or a CAROUSEL that ended up with a
            # single item.
            payload["media_type"] = "REELS"
            payload["video_url"] = url
            payload.update(reel_cover_fields(content.extra))
            payload.update(ai_disclosure_fields(content.extra))
            payload.update(collaborator_fields(content.extra))
        else:
            payload["image_url"] = url
            payload.update(ai_disclosure_fields(content.extra))
            payload.update(collaborator_fields(content.extra))

        # Step 1: create container
        container_id = self._create_container(access_token, ig_user_id, payload)

        # Step 2: wait for container to be ready
        self._wait_for_container(access_token, container_id)

        # Step 3: publish
        return self._publish_container(access_token, ig_user_id, container_id)

    def _publish_carousel(self, access_token: str, ig_user_id: str, content: PublishContent) -> PublishResult:
        """Publish a carousel post with multiple media items."""
        child_ids: list[str] = []

        for index, url in enumerate(content.media_urls):
            child_payload: dict = {
                "is_carousel_item": True,
            }
            if content.is_video(index):
                child_payload["media_type"] = "VIDEO"
                child_payload["video_url"] = url
            else:
                child_payload["image_url"] = url

            child_id = self._create_container(access_token, ig_user_id, child_payload)
            self._wait_for_container(access_token, child_id)
            child_ids.append(child_id)

        # Create carousel container
        carousel_payload: dict = {
            "media_type": "CAROUSEL",
            "children": ",".join(child_ids),
        }
        if content.text:
            carousel_payload["caption"] = content.text
        # On the parent only: Instagram rejects the field on carousel children.
        carousel_payload.update(ai_disclosure_fields(content.extra))
        carousel_payload.update(collaborator_fields(content.extra))

        carousel_id = self._create_container(access_token, ig_user_id, carousel_payload)
        self._wait_for_container(access_token, carousel_id)

        return self._publish_container(access_token, ig_user_id, carousel_id)

    def _create_container(self, access_token: str, ig_user_id: str, payload: dict) -> str:
        resp = self._request(
            "POST",
            f"{BASE_URL}/{ig_user_id}/media",
            access_token=access_token,
            json=payload,
        )
        data = resp.json()
        container_id = data.get("id")
        if not container_id:
            raise PublishError(
                "Failed to create Instagram media container",
                platform=self.platform_name,
                raw_response=data,
            )
        return container_id

    def _wait_for_container(self, access_token: str, container_id: str) -> None:
        """Poll container status until FINISHED or error."""

        def finished() -> bool:
            resp = self._request(
                "GET",
                f"{BASE_URL}/{container_id}",
                access_token=access_token,
                params={"fields": "status_code,status"},
            )
            data = resp.json()
            status = data.get("status_code", "")
            if status == "ERROR":
                raise PublishError(
                    f"Instagram container failed: {data.get('status', 'unknown error')}",
                    platform=self.platform_name,
                    raw_response=data,
                )
            return status == "FINISHED"

        self._poll_until(
            finished,
            deadline=time.monotonic() + CONTAINER_POLL_TIMEOUT,
            interval=CONTAINER_POLL_INTERVAL,
            on_timeout=lambda: PublishError("Instagram container processing timed out", platform=self.platform_name),
        )

    def _publish_container(self, access_token: str, ig_user_id: str, container_id: str) -> PublishResult:
        resp = self._request(
            "POST",
            f"{BASE_URL}/{ig_user_id}/media_publish",
            access_token=access_token,
            json={"creation_id": container_id},
        )
        data = resp.json()
        media_id = data.get("id", "")
        return PublishResult(
            platform_post_id=media_id,
            url=f"https://www.instagram.com/p/{media_id}/",
            extra=data,
        )

    # ------------------------------------------------------------------
    # Comments
    # ------------------------------------------------------------------

    def publish_comment(self, access_token: str, post_id: str, text: str) -> CommentResult:
        """Comment on a media item (used for the first comment).

        No ``fields`` param: Meta answers a comment POST that carries one with
        error code 20 / subcode 1772107 ("does not support the requested
        response format") *after* creating the comment. The call then reads as a
        clean 400, the retry queue re-sends it, and the account ends up with one
        comment per attempt.
        """
        resp = self._request(
            "POST",
            f"{BASE_URL}/{post_id}/comments",
            access_token=access_token,
            json={"message": text},
        )
        data = resp.json()
        return CommentResult(platform_comment_id=data["id"], extra=data)

    def find_own_comment(self, access_token: str, post_id: str, text: str) -> str | None:
        """Find a comment this account already left on ``post_id``.

        Called before retrying a first comment whose previous attempt failed —
        the platform may have created it anyway.
        """
        return find_own_instagram_comment(
            self._request,
            api_base=BASE_URL,
            access_token=access_token,
            media_id=post_id,
            text=text,
            # Both set by _resolve_publish_credentials in apps/publisher/engine.py.
            own_id=str(self.credentials.get("ig_user_id") or ""),
            own_handle=str(self.credentials.get("account_handle") or ""),
        )

    # ------------------------------------------------------------------
    # Analytics
    # ------------------------------------------------------------------

    def get_post_metrics(self, access_token: str, post_id: str) -> PostMetrics:
        fields = self._get_media_fields(access_token, post_id)
        values, errors = fetch_insights_safe(
            self._request,
            platform=self.platform_name,
            endpoint=f"{BASE_URL}/{post_id}/insights",
            access_token=access_token,
            metrics=INSTAGRAM_MEDIA_INSIGHTS,
            endpoint_type="media",
            require_success=True,
        )
        likes = values.get("likes", fields.get("like_count", 0))
        comments = values.get("comments", fields.get("comments_count", 0))

        return PostMetrics(
            reach=values.get("reach", 0),
            likes=likes,
            comments=comments,
            saves=values.get("saved", 0),
            shares=values.get("shares", 0),
            video_views=values.get("views", 0),
            extra={
                "total_interactions": values.get("total_interactions", 0),
                "raw_fields": fields,
                "raw_insights": values,
                "insight_errors": errors,
            },
        )

    def get_account_metrics(self, access_token: str, date_range: tuple[datetime, datetime]) -> AccountMetrics:
        ig_user_id = self.credentials.get("ig_user_id", "me")
        since = int(date_range[0].timestamp())
        until = int(date_range[1].timestamp())
        values, errors = fetch_insights_safe(
            self._request,
            platform=self.platform_name,
            endpoint=f"{BASE_URL}/{ig_user_id}/insights",
            access_token=access_token,
            metrics=INSTAGRAM_ACCOUNT_INSIGHTS,
            base_params={
                "period": "day",
                "since": since,
                "until": until,
            },
            metric_params={
                "views": {"metric_type": "total_value"},
                "accounts_engaged": {"metric_type": "total_value"},
                "total_interactions": {"metric_type": "total_value"},
            },
            endpoint_type="account",
            require_success=True,
        )
        profile = self._get_profile_fields(access_token, ig_user_id)
        # ``None`` means the fetch FAILED (vs a real 0): leave followers unset so
        # _account_metrics_to_dict skips it and we don't poison the snapshot with 0.
        followers = profile.get("followers_count", 0) if profile is not None else None

        return AccountMetrics(
            reach=values.get("reach", 0),
            followers=followers,
            extra={
                "views": values.get("views", 0),
                "accounts_engaged": values.get("accounts_engaged", 0),
                "total_interactions": values.get("total_interactions", 0),
                "raw_insights": values,
                "insight_errors": errors,
            },
        )

    # ------------------------------------------------------------------
    # Inbox
    # ------------------------------------------------------------------

    def get_messages(self, access_token: str, since: datetime | None = None) -> list[InboxMessage]:
        messages = InstagramMessageBatch()
        failures = []
        for label, fetch in (("comment", self._fetch_media_comments), ("DM", self._fetch_direct_messages)):
            try:
                batch = fetch(access_token, since)
                messages.extend(batch)
                if isinstance(batch, InstagramMessageBatch):
                    messages.poll_state = batch.poll_state
            except Exception as exc:
                failures.append(exc)
                logger.warning("Instagram %s poll failed: error_type=%s", label, type(exc).__name__)
        if failures and not messages and messages.poll_state is None:
            raise failures[0]
        return messages

    def _fetch_direct_messages(self, access_token: str, since: datetime | None = None) -> list[InboxMessage]:
        page_id = self.credentials.get("page_id")
        # Legacy comment-only connections can still sync their comments.
        if not page_id or self.credentials.get("messaging_access") is False:
            return []
        if "instagram_manage_messages" in self.credentials.get("missing_scopes", []):
            return []
        return fetch_instagram_page_messages(
            self._request,
            base_url=BASE_URL,
            page_id=page_id,
            owner_id=self.credentials.get("ig_user_id"),
            access_token=access_token,
            since=since,
            poll_state=self.credentials.get("instagram_dm_poll_state"),
        )

    def reply_to_message(
        self, access_token: str, message_id: str, text: str, extra: dict | None = None, *, human_agent: bool = False
    ) -> ReplyResult:
        page_id = self.credentials.get("page_id")
        recipient_id = resolve_recipient_id(extra)
        if not page_id:
            raise MessagingError(
                "Reconnect Instagram to obtain its linked Page and Page token.", platform=self.platform_name
            )
        if not recipient_id:
            raise MessagingError(
                "The original message is missing its Instagram-scoped sender ID.", platform=self.platform_name
            )
        validate_instagram_text(text, platform=self.platform_name)
        data = self._request(
            "POST",
            f"{BASE_URL}/{page_id}/messages",
            access_token=access_token,
            json=build_send_payload(recipient_id, text, human_agent=human_agent),
        ).json()
        return ReplyResult(platform_message_id=require_message_id(data, platform=self.platform_name), extra=data)

    def _fetch_media_comments(self, access_token: str, since: datetime | None = None) -> list[InboxMessage]:
        """Poll comments on the account's recent media.

        Polling is the fallback for missed or unavailable comment webhooks.
        """
        ig_user_id = str(self.credentials.get("ig_user_id") or "")
        if not ig_user_id:
            # Deliberately not falling back to ``_get_ig_user_id``: it picks the
            # first Page with a linked IG account, and on a multi-page login
            # that is a different account whose media we would poll into this
            # workspace's inbox.
            logger.warning("Skipping Instagram comment poll: no ig_user_id in credentials")
            return []

        return fetch_instagram_comments(
            self._request,
            platform=self.platform_name,
            host=BASE_URL,
            media_url=f"{BASE_URL}/{ig_user_id}/media",
            access_token=access_token,
            since=since,
            owner_id=ig_user_id,
            owner_handle=str(self.credentials.get("account_handle") or ""),
        )

    def reply_to_comment(self, access_token: str, comment_id: str, text: str, extra: dict | None = None) -> ReplyResult:
        """Reply to a comment, or comment on a media item.

        Which object and edge to post to depends on what the inbox item is —
        see ``resolve_comment_reply_target``.
        """
        target, edge = resolve_comment_reply_target(comment_id, extra)
        resp = self._request(
            "POST",
            f"{BASE_URL}/{target}/{edge}",
            access_token=access_token,
            json={"message": text},
        )
        data = resp.json()
        return ReplyResult(platform_message_id=data.get("id", ""), extra=data)

    def set_comment_hidden(self, access_token: str, comment_id: str, hidden: bool) -> None:
        set_instagram_comment_hidden(
            self._request,
            platform=self.platform_name,
            api_base=BASE_URL,
            access_token=access_token,
            comment_id=comment_id,
            hidden=hidden,
        )

    def delete_comment(self, access_token: str, comment_id: str) -> None:
        delete_instagram_comment(
            self._request,
            platform=self.platform_name,
            api_base=BASE_URL,
            access_token=access_token,
            comment_id=comment_id,
        )

    def inspect_token(self, access_token: str) -> dict | None:
        """Inspect credential identity without confusing Page scopes with consent."""
        client_id = self.credentials.get("client_id")
        client_secret = self.credentials.get("client_secret")
        if not client_id or not client_secret:
            return None
        resp = self._request(
            "GET",
            f"{BASE_URL}/debug_token",
            params={"input_token": access_token, "access_token": f"{client_id}|{client_secret}"},
        )
        return resp.json().get("data") or None

    def get_user_granted_scopes(self, user_access_token: str = "", *, user_id: str = "") -> set[str] | None:
        """Read the person's consent, using their token or an app-authorized ID."""
        access_token = user_access_token
        target = "me"
        if user_id:
            client_id = self.credentials.get("client_id")
            client_secret = self.credentials.get("client_secret")
            if not client_id or not client_secret:
                return None
            access_token = f"{client_id}|{client_secret}"
            target = user_id
        if not access_token:
            return None
        resp = self._request("GET", f"{BASE_URL}/{target}/permissions", access_token=access_token)
        data = resp.json().get("data")
        if not isinstance(data, list):
            return None
        return {row["permission"] for row in data if row.get("status") == "granted" and row.get("permission")}

    def get_granted_scopes(self, access_token: str) -> set[str] | None:
        """Read the grant back by inspecting the token itself.

        Not ``/me/permissions``: these accounts hold a *Page* token, and ``/me``
        resolves to whatever the token identifies — the Page, which has no
        ``permissions`` edge. ``/debug_token`` reports the scopes carried by any
        token, Page ones included, and is the documented way to ask.

        Needs an app access token to make the call, so a provider built without
        app credentials reports "unknown" rather than guessing.
        """
        client_id = self.credentials.get("client_id")
        client_secret = self.credentials.get("client_secret")
        if not client_id or not client_secret:
            return None

        try:
            resp = self._request(
                "GET",
                f"{BASE_URL}/debug_token",
                params={
                    "input_token": access_token,
                    # Meta's documented app-token form. Never log this.
                    "access_token": f"{client_id}|{client_secret}",
                },
            )
        except ProviderError:
            logger.warning("Could not read granted permissions for %s", self.platform_name)
            return None

        data = resp.json().get("data") or {}
        scopes = data.get("scopes")
        if scopes is None:
            # A token Meta declines to describe is unknown, not unscoped.
            return None
        return set(scopes)

    def revoke_token(self, access_token: str) -> bool:
        """Deliberately a no-op — see ``FacebookProvider.revoke_token``.

        This connection shares the Facebook user's grant, so revoking it would
        also sever every sibling connection. Left explicit rather than
        inherited so the next reader does not "fix" it by adding
        DELETE /me/permissions.
        """
        return False

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------

    def subscribe_webhooks(self, access_token: str, account_id: str) -> bool:
        """Subscribe to Instagram webhooks on the Instagram user.

        ``account_id`` is the IG user ID, not the ID of the Facebook Page the
        account is linked to — see ``INSTAGRAM_WEBHOOK_FIELDS`` for why the Page
        cannot carry these fields. The app must also be subscribed to the
        Instagram object in the Meta App Dashboard; no API call can set that.
        """
        failures = []
        needs_reconnect = False
        try:
            resp = self._request(
                "POST",
                f"{BASE_URL}/{account_id}/subscribed_apps",
                access_token=access_token,
                params={"subscribed_fields": ",".join(INSTAGRAM_WEBHOOK_FIELDS)},
            )
            if not resp.json().get("success"):
                failures.append("Comment/mention notifications were not enabled.")
        except Exception as exc:
            needs_reconnect |= meta_subscription_needs_reconnect(exc)
            failures.append(
                "Comment/mention notifications failed. Reconnect Instagram to restore comment permissions."
                if needs_reconnect
                else "Comment/mention notifications failed. Try again."
            )
        page_id = self.credentials.get("page_id")
        if page_id:
            missing = set(self.credentials.get("missing_scopes", []))
            if "pages_manage_metadata" in missing:
                failures.append("DM notifications require Page metadata permissions. Reconnect Instagram.")
                needs_reconnect = True
            elif "instagram_manage_messages" in missing and not self.dm_oauth_scopes_enabled:
                # The account cannot grant a permission we deliberately omit.
                # Keep its comment subscription without prompting a reconnect.
                pass
            elif "instagram_manage_messages" in missing or self.credentials.get("messaging_access") is False:
                failures.append(
                    "DM notifications require messaging permissions and Page messaging access. Reconnect Instagram."
                )
                needs_reconnect = True
            else:
                try:
                    if not merge_page_message_subscription(
                        self._request,
                        base_url=BASE_URL,
                        page_id=page_id,
                        access_token=access_token,
                        app_id=self.credentials.get("client_id"),
                    ):
                        failures.append("DM notifications could not be confirmed on the linked Page.")
                except Exception as exc:
                    dm_needs_reconnect = meta_subscription_needs_reconnect(exc)
                    needs_reconnect |= dm_needs_reconnect
                    failures.append(
                        "DM notifications failed. Check messaging permissions and reconnect Instagram."
                        if dm_needs_reconnect
                        else "DM notifications failed. Try again."
                    )
        if failures:
            raise WebhookChannelError(" ".join(failures), platform=self.platform_name, needs_reconnect=needs_reconnect)
        return True

    def unsubscribe_webhooks(self, access_token: str, account_id: str) -> bool:
        resp = self._request(
            "DELETE",
            f"{BASE_URL}/{account_id}/subscribed_apps",
            access_token=access_token,
        )
        success = bool(resp.json().get("success"))
        page_id = self.credentials.get("page_id")
        if page_id and not self.credentials.get("preserve_page_subscription"):
            self._request("DELETE", f"{BASE_URL}/{page_id}/subscribed_apps", access_token=access_token)
        return success

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_ig_user_id(self, access_token: str) -> str:
        """Resolve the Instagram Business Account ID from the connected
        Facebook Page.

        The IG user ID can be stored in credentials to avoid an extra API call.
        """
        if "ig_user_id" in self.credentials:
            return self.credentials["ig_user_id"]

        # Get pages and find the one with an instagram_business_account
        resp = self._request(
            "GET",
            f"{BASE_URL}/me/accounts",
            access_token=access_token,
            params={"fields": "id,instagram_business_account"},
        )
        for page in resp.json().get("data", []):
            ig_account = page.get("instagram_business_account")
            if ig_account:
                return ig_account["id"]

        raise APIError(
            "No Instagram Business Account found linked to any Facebook Page",
            platform=self.platform_name,
        )

    def _get_profile_fields(self, access_token: str, ig_user_id: str) -> dict | None:
        # Returns ``None`` on failure so callers can distinguish a failed fetch
        # from a successful one with no data (a genuine 0).
        try:
            return self._request(
                "GET",
                f"{BASE_URL}/{ig_user_id}",
                access_token=access_token,
                params={"fields": "id,username,name,profile_picture_url,followers_count,media_count"},
            ).json()
        except APIError as exc:
            logger.debug("Instagram profile fields unavailable for %s: %s", ig_user_id, exc)
            return None

    def _get_media_fields(self, access_token: str, media_id: str) -> dict:
        try:
            return self._request(
                "GET",
                f"{BASE_URL}/{media_id}",
                access_token=access_token,
                params={"fields": ",".join(INSTAGRAM_MEDIA_FIELDS)},
            ).json()
        except APIError as exc:
            logger.debug("Instagram media fields unavailable for %s: %s", media_id, exc)
            return {}
