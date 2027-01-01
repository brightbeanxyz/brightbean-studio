"""YouTube Data API v3 provider."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit

import httpx

from .base import SocialProvider
from .exceptions import APIError, OAuthError, ProviderError, PublishError, QuotaExceededError, TokenExpiredError
from .google_errors import (
    AUTH_REASONS,
    QUOTA_REASONS,
    THROTTLE_REASONS,
    google_error_reasons,
    next_google_quota_reset,
)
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

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API_BASE = "https://www.googleapis.com/youtube/v3"
UPLOAD_BASE = "https://www.googleapis.com/upload/youtube/v3"
ANALYTICS_BASE = "https://youtubeanalytics.googleapis.com/v2"

# ``videos.insert``: both the resumable-session POST and the PUT that carries
# the bytes, whose Location URL keeps this path and adds an ``upload_id``.
# Matched on the path rather than the whole upload host, because
# ``thumbnails.set`` lives under ``/upload/`` too but is charged to the regular
# pool.
_VIDEOS_INSERT_PATH = urlsplit(f"{UPLOAD_BASE}/videos").path

# YouTube Analytics caps a ``filters=video==<id>,<id>,...`` list at 500 IDs
# per request. Larger inputs to :meth:`YouTubeProvider.get_post_analytics`
# are split into multiple requests transparently.
_ANALYTICS_VIDEO_FILTER_CHUNK = 500

# ``videos.list`` accepts up to 50 ids in one ``id=a,b,c`` request and charges
# the same 1 quota unit as a single-id call, so batching is a straight 50x
# reduction in quota spend for the per-post metrics sweep.
_DATA_API_VIDEO_ID_CHUNK = 50

# ``videos.batchGetStats``: the counts of up to 50 videos for 1 unit, from a
# daily bucket of its own (10,000 units), so it leaves the regular pool alone.
_BATCH_STATS_URL = f"{API_BASE}/videos:batchGetStats"
_BATCH_STATS_PATH = urlsplit(_BATCH_STATS_URL).path

# What a write costs in the regular pool; every read is 1 unit.
_WRITE_UNITS = 50

# How long to stand down after a per-second throttle (as opposed to a spent
# daily quota). Long enough for a burst to clear, short enough that a momentary
# spike doesn't cost the rest of the day's syncing.
_THROTTLE_COOLDOWN = timedelta(minutes=5)

# Bounds on a routine comment poll. Both exist because ``commentThreads.list``
# charges a quota unit per page against a budget the whole deployment shares,
# and an unbounded walk of a channel's history repeated all day is what spends
# it. See :meth:`YouTubeProvider.get_messages`.
#
# The lookback is the width of the early exit, not a guess at clock skew: a
# comment thread sorts by its *top-level* comment, so a thread answered a minute
# ago can sit behind threads published hours later. Two hours buys several pages
# of slack on a busy channel; anything a reply older than that needs is the
# weekly deep sweep's job, because no finite lookback catches a reply to a
# year-old video.
_COMMENT_LOOKBACK = timedelta(hours=2)

# The backstop for a channel busy enough that even its recent traffic runs past
# the lookback. Five pages is 500 threads — far more than a 30-minute window
# produces on any real channel, so hitting it means something unusual.
_MAX_COMMENT_PAGES = 5

# The deep sweep's ceiling. Larger, because walking further back is its whole
# job — but not absent: without a cap a channel with 50,000 threads spends 500
# units in one synchronous call inside a 5-minute cycle, which is the exact
# failure the bounds above exist to prevent. 50 pages reaches 5,000 threads,
# deep enough that anything past it is history no comment poll should be
# reconstructing.
_MAX_DEEP_COMMENT_PAGES = 50


def _quota_scope_for(url: str) -> str:
    """Which of YouTube's separately metered budgets a request to ``url`` spends.

    Read off the request because the response cannot say: Google refuses a
    spent budget with the same ``quotaExceeded`` / ``youtube.quota`` whichever
    one it is. The request can — only the Analytics host spends the Analytics
    quota, and only ``videos.insert`` spends the upload bucket.

    Each is kept apart because a block is keyed on this name, and a refusal
    filed under the wrong one stops calls that still have budget: the
    Analytics sync because the Data API ran dry, or the inbox, analytics and
    health checks for the rest of the day because 100 uploads went out.

    ``videos.batchGetStats`` has its own as well: its refusal must not stop the
    readers of the regular pool, whose ``videos.list`` still answers.

    ``search.list`` has its own bucket too, but nothing here calls it.
    """
    if url.startswith(ANALYTICS_BASE):
        return "analytics"
    path = urlsplit(url).path.rstrip("/")
    if path == _VIDEOS_INSERT_PATH:
        return "upload"
    if path == _BATCH_STATS_PATH:
        return "stats"
    return "data"


def _data_units_for(method: str, url: str) -> int:
    """What a request to ``url`` costs the regular Data API pool, in units."""
    if _quota_scope_for(url) != "data" or not url.startswith((API_BASE, UPLOAD_BASE)):
        return 0
    return 1 if method.upper() == "GET" else _WRITE_UNITS


class YouTubeMessageBatch(list[InboxMessage]):
    """Messages plus the cursor left by a page cap, if the walk is incomplete."""

    def __init__(self, messages: list[InboxMessage], next_page_token: str | None = None):
        super().__init__(messages)
        self.next_page_token = next_page_token


class YouTubeProvider(SocialProvider):
    """YouTube Data API v3 provider using Google OAuth 2.0."""

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        # Counted before the request: Google charges a refused one too.
        self.data_units_spent += _data_units_for(method, url)
        return super()._request(method, url, **kwargs)

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    @property
    def platform_name(self) -> str:
        return "YouTube"

    @property
    def auth_type(self) -> AuthType:
        return AuthType.OAUTH2

    @property
    def max_caption_length(self) -> int:
        return 5000

    @property
    def supported_post_types(self) -> list[PostType]:
        return [PostType.VIDEO, PostType.SHORT]

    @property
    def supported_media_types(self) -> list[MediaType]:
        return [MediaType.MP4, MediaType.MOV]

    @property
    def required_scopes(self) -> list[str]:
        scopes = [
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube.readonly",
            "https://www.googleapis.com/auth/youtube.force-ssl",
        ]
        if self.include_analytics_scopes:
            scopes.extend(self.analytics_only_scopes)
        return scopes

    @property
    def analytics_only_scopes(self) -> list[str]:
        # Required for the YouTube Analytics API (watch time, retention,
        # demographics). Only requested when analytics is enabled so the
        # Google OAuth consent screen doesn't list it when not needed.
        return ["https://www.googleapis.com/auth/yt-analytics.readonly"]

    @property
    def rate_limits(self) -> RateLimitConfig:
        # Since 2026-06-01 the Data API meters three daily budgets, each per
        # Google Cloud project (so shared by every channel on this deployment)
        # and each reset at midnight US/Pacific: ``videos.insert`` and
        # ``search.list`` get 100 calls apiece at 1 unit a call, and every other
        # method shares the regular 10,000 units. An upload therefore no longer
        # spends the pool the inbox, analytics and health check live on — its
        # custom thumbnail (``thumbnails.set``, 50 units) and first comment
        # (``commentThreads.insert``, 50) still do.
        return RateLimitConfig(
            requests_per_hour=600,
            requests_per_day=10000,
            publish_per_day=100,
            extra={"quota_units_per_day": 10000, "videos_insert_per_day": 100, "search_list_per_day": 100},
        )

    # ------------------------------------------------------------------
    # OAuth
    # ------------------------------------------------------------------

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        params = {
            "client_id": self.credentials["client_id"],
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": " ".join(self.required_scopes),
            "response_type": "code",
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        resp = self._request(
            "POST",
            TOKEN_URL,
            data={
                "code": code,
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        body = resp.json()
        if "access_token" not in body:
            raise OAuthError(
                f"YouTube token exchange failed: {body}",
                platform=self.platform_name,
                raw_response=body,
            )
        return OAuthTokens(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token"),
            expires_in=body.get("expires_in"),
            scope=body.get("scope"),
            raw_response=body,
        )

    def refresh_token(self, refresh_token: str) -> OAuthTokens:
        resp = self._request(
            "POST",
            TOKEN_URL,
            data={
                "refresh_token": refresh_token,
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
                "grant_type": "refresh_token",
            },
        )
        body = resp.json()
        if "access_token" not in body:
            raise OAuthError(
                f"YouTube token refresh failed: {body}",
                platform=self.platform_name,
                raw_response=body,
            )
        return OAuthTokens(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token", refresh_token),
            expires_in=body.get("expires_in"),
            scope=body.get("scope"),
            raw_response=body,
        )

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------

    def get_profile(self, access_token: str, *, channel_id: str | None = None) -> AccountProfile:
        resp = self._request(
            "GET",
            f"{API_BASE}/channels",
            access_token=access_token,
            params={"part": "snippet,statistics", "mine": "true"},
        )
        body = resp.json()
        items = body.get("items", [])
        if not items:
            return AccountProfile(platform_id="", name="Unknown")

        if channel_id:
            while not any(item.get("id") == channel_id for item in items) and body.get("nextPageToken"):
                resp = self._request(
                    "GET",
                    f"{API_BASE}/channels",
                    access_token=access_token,
                    params={"part": "snippet,statistics", "mine": "true", "pageToken": body["nextPageToken"]},
                )
                body = resp.json()
                items = body.get("items", [])
            channel = next((item for item in items if item.get("id") == channel_id), None)
            if channel is None:
                return AccountProfile(platform_id="", name="Unknown")
        else:
            channel = items[0]
        snippet = channel.get("snippet", {})
        stats = channel.get("statistics", {})
        thumbnails = snippet.get("thumbnails", {})
        avatar = thumbnails.get("default", {}).get("url") or thumbnails.get("medium", {}).get("url")
        return AccountProfile(
            platform_id=channel["id"],
            name=snippet.get("title", ""),
            handle=snippet.get("customUrl"),
            avatar_url=avatar,
            follower_count=int(stats.get("subscriberCount", 0)),
            extra={
                "view_count": int(stats.get("viewCount", 0)),
                "video_count": int(stats.get("videoCount", 0)),
            },
        )

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        if content.post_type not in (PostType.VIDEO, PostType.SHORT):
            raise PublishError(
                "YouTube only supports VIDEO and SHORT post types",
                platform=self.platform_name,
                retryable=False,
            )

        title = content.title or content.text or ""
        description = content.description or content.text or ""

        # Shorts: add #Shorts tag if not already present
        if content.post_type == PostType.SHORT and "#Shorts" not in title:
            title = f"{title} #Shorts".strip()

        privacy_status = content.extra.get("privacy_status", "public")
        made_for_kids = content.extra.get("self_declared_made_for_kids", False)
        category_id = content.extra.get("category_id", "22")  # 22 = People & Blogs
        tags = content.extra.get("tags", [])

        metadata = {
            "snippet": {
                "title": title[:100],
                "description": description[: self.max_caption_length],
                "tags": tags,
                "categoryId": category_id,
            },
            "status": {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": made_for_kids,
            },
        }

        # Step 1: Initiate resumable upload
        init_resp = self._request(
            "POST",
            f"{UPLOAD_BASE}/videos",
            access_token=access_token,
            params={"uploadType": "resumable", "part": "snippet,status"},
            json=metadata,
        )
        upload_uri = init_resp.headers.get("Location")
        if not upload_uri:
            raise PublishError(
                "YouTube did not return a resumable upload URI",
                platform=self.platform_name,
            )

        # Step 2: Upload video binary. Streamed from disk — reading it into a
        # bytes object first put the entire video in RSS, which on a small
        # worker dyno is the difference between publishing and an OOM kill.
        if content.media_files:
            video_path = content.media_files[0]
            video_size = os.path.getsize(video_path)

            with open(video_path, "rb") as video:
                upload_resp = self._request(
                    "PUT",
                    upload_uri,
                    headers={
                        "Content-Type": "video/*",
                        "Content-Length": str(video_size),
                    },
                    data=video,
                    timeout=300.0,
                )
            upload_body = upload_resp.json()
            video_id = upload_body.get("id", "")

            # Step 3 (optional): upload custom thumbnail
            thumbnail_path = content.extra.get("thumbnail_file")
            if video_id and thumbnail_path:
                try:
                    with open(thumbnail_path, "rb") as tf:
                        thumb_data = tf.read()
                    # Guess content type from extension
                    ext = thumbnail_path.lower().rsplit(".", 1)[-1]
                    thumb_ct = "image/png" if ext == "png" else "image/jpeg"
                    self._request(
                        "POST",
                        f"{UPLOAD_BASE}/thumbnails/set",
                        access_token=access_token,
                        params={"videoId": video_id, "uploadType": "media"},
                        headers={
                            "Content-Type": thumb_ct,
                            "Content-Length": str(len(thumb_data)),
                        },
                        data=thumb_data,
                        timeout=60.0,
                    )
                except Exception:
                    logger.exception("Custom thumbnail upload failed for video %s", video_id)

            return PublishResult(
                platform_post_id=video_id,
                url=f"https://www.youtube.com/watch?v={video_id}" if video_id else None,
                # The ID above is sufficient. Persisting the resource here
                # also copies it into composer settings, clones and history.
                extra={},
            )

        raise PublishError(
            "No video file provided (media_files required)",
            platform=self.platform_name,
            retryable=False,
        )

    # ------------------------------------------------------------------
    # Comments
    # ------------------------------------------------------------------

    def publish_comment(self, access_token: str, post_id: str, text: str) -> CommentResult:
        resp = self._request(
            "POST",
            f"{API_BASE}/commentThreads",
            access_token=access_token,
            params={"part": "snippet"},
            json={
                "snippet": {
                    "videoId": post_id,
                    "topLevelComment": {
                        "snippet": {
                            "textOriginal": text,
                        }
                    },
                }
            },
        )
        body = resp.json()
        comment_id = body.get("id", "")
        return CommentResult(
            platform_comment_id=comment_id,
            extra=body,
        )

    # ------------------------------------------------------------------
    # Inbox
    # ------------------------------------------------------------------

    def get_inbox_context(self, access_token: str, message_type: str, extra: dict | None = None) -> list[dict]:
        """The video and the comment an inbox item answers (1 quota unit each)."""
        from .inbox_context import youtube_context

        return youtube_context(
            self._request,
            base_url=API_BASE,
            access_token=access_token,
            message_type=message_type,
            extra=extra,
            platform=self.platform_name,
        )

    def get_messages(
        self,
        access_token: str,
        since: datetime | None = None,
        *,
        deep: bool = False,
        page_token: str | None = None,
        channel_id: str | None = None,
        stored_reply_counts: Callable[[list[str]], Mapping[str, int]] | None = None,
    ) -> YouTubeMessageBatch:
        """Comment threads on this channel, newest first.

        ``commentThreads.list`` costs a quota unit per page, and the Data API
        grants 10,000 units a day to the whole OAuth client — every account
        connected to this deployment, not each one. So walking a channel's
        entire comment history on a poll that repeats all day is the one thing
        this must not do: ten channels deep-paging every five minutes spend the
        day's budget before noon, and then nearly everything YouTube stops —
        the inbox, analytics, reconnecting the accounts, and the thumbnail and
        first comment on each new video — until the quota rolls over at
        midnight US/Pacific. Only the upload itself carries on, because
        ``videos.insert`` draws on a bucket of its own.

        A normal poll therefore stops early. ``order=time`` returns threads
        newest first, so once a page ends older than ``since`` there is nothing
        newer behind it. ``_COMMENT_LOOKBACK`` widens that edge, because a
        thread sorts by its *top-level* comment: one answered today can sit
        pages deep behind its original publish date. ``_MAX_COMMENT_PAGES`` is
        the backstop for a channel whose recent traffic alone runs long.

        ``deep=True`` drops the early exit for the weekly sweep and raises the
        per-call page cap. A capped batch returns ``next_page_token`` so the
        caller can resume later without spending an unbounded number of units
        in one cycle. It still honours ``since`` when deciding what to emit.

        The two ``since`` filters below are deliberately separate. A thread
        whose top-level comment predates ``since`` can still carry a reply
        posted seconds ago, so skipping the whole thread — as this did — lost
        the reply with it.

        ``channel_id`` is the channel stored at connect time. Passing it skips
        the ``channels.list`` lookup, which was half of every routine poll's
        cost for an answer that never changes. Without it the lookup still
        runs, for a row that predates the stored id.

        ``stored_reply_counts`` is asked, once per page, how many replies are
        already stored for the threads on that page that YouTube only partly
        embeds. A history walk otherwise fetches every reply page of every such
        thread, even one the previous sweep imported in full. A thread is
        skipped only when the stored count *equals* ``totalReplyCount``: a
        higher stored count means replies were deleted upstream and may hide a
        new one, so it is fetched. Embedded replies are always read.
        """
        if not channel_id:
            # Counted before the call, not after, so a request that raises
            # still shows up in the tally — and counted with ``+=`` so an auth
            # retry adds to what the first attempt bought instead of replacing
            # it. A refusal on quota is not charged upstream, so this is a
            # ceiling on the real spend, which is the safe direction to be
            # wrong in. See SocialProvider.last_call_quota_units.
            self.last_call_quota_units += 1
            ch_resp = self._request(
                "GET",
                f"{API_BASE}/channels",
                access_token=access_token,
                params={"part": "id", "mine": "true"},
            )
            ch_items = ch_resp.json().get("items", [])
            if not ch_items:
                return YouTubeMessageBatch([])
            channel_id = ch_items[0]["id"]

        # How far back a page may reach before paging stops. ``None`` means "no
        # floor" — a first sync (no ``since``) and the deep sweep both want the
        # page cap, or nothing at all, to be what ends the walk.
        cutoff = None if (since is None or deep) else since - _COMMENT_LOOKBACK
        max_pages = _MAX_DEEP_COMMENT_PAGES if deep else _MAX_COMMENT_PAGES

        messages: list[InboxMessage] = []
        pages = 0
        continuation: str | None = None

        while True:
            params: dict = {
                "part": "snippet,replies",
                "allThreadsRelatedToChannelId": channel_id,
                "maxResults": 100,
                "order": "time",
            }
            if page_token:
                params["pageToken"] = page_token

            self.last_call_quota_units += 1
            resp = self._request(
                "GET",
                f"{API_BASE}/commentThreads",
                access_token=access_token,
                params=params,
            )
            body = resp.json()
            pages += 1

            # The oldest thread on this page, for the early exit below. Read
            # from the response rather than tracked through the loop so a
            # thread skipped for emission still counts toward how far back the
            # page reached.
            oldest_on_page: datetime | None = None

            # Threads YouTube only partly embedded. Looked up per page so a
            # walk capped at a few pages never loads the whole history's counts.
            stored_counts: Mapping[str, int] = {}
            if (deep or since is None) and stored_reply_counts is not None:
                partial = [
                    thread["snippet"]["topLevelComment"]["id"]
                    for thread in body.get("items", [])
                    if thread["snippet"].get("totalReplyCount", 0) > len(thread.get("replies", {}).get("comments", []))
                ]
                if partial:
                    stored_counts = stored_reply_counts(partial)

            for thread in body.get("items", []):
                top_snippet = thread["snippet"]["topLevelComment"]["snippet"]
                published = datetime.fromisoformat(top_snippet["publishedAt"].replace("Z", "+00:00"))
                if oldest_on_page is None or published < oldest_on_page:
                    oldest_on_page = published

                top_comment_id = thread["snippet"]["topLevelComment"]["id"]
                video_id = top_snippet["videoId"]

                if not since or published >= since:
                    messages.append(
                        InboxMessage(
                            platform_message_id=top_comment_id,
                            sender_id=top_snippet.get("authorChannelId", {}).get("value", ""),
                            sender_name=top_snippet.get("authorDisplayName", ""),
                            text=top_snippet.get("textDisplay", ""),
                            timestamp=published,
                            message_type="comment",
                            extra={
                                "video_id": video_id,
                                "comment_id": top_comment_id,
                                "sender_avatar_url": top_snippet.get("authorProfileImageUrl", ""),
                            },
                        )
                    )

                # YouTube embeds only a subset for threads with many replies.
                # A full history walk must fetch the rest or its new replies to
                # old threads can remain invisible despite reaching the thread.
                replies = thread.get("replies", {}).get("comments", [])
                total_replies = thread["snippet"].get("totalReplyCount", 0)
                already_stored = stored_counts.get(top_comment_id) == total_replies
                if (deep or since is None) and total_replies > len(replies) and not already_stored:
                    replies = self._all_comment_replies(access_token, top_comment_id)
                for reply in replies:
                    r_snippet = reply["snippet"]
                    r_published = datetime.fromisoformat(r_snippet["publishedAt"].replace("Z", "+00:00"))
                    if since and r_published < since:
                        continue
                    messages.append(
                        InboxMessage(
                            platform_message_id=reply["id"],
                            sender_id=r_snippet.get("authorChannelId", {}).get("value", ""),
                            sender_name=r_snippet.get("authorDisplayName", ""),
                            text=r_snippet.get("textDisplay", ""),
                            timestamp=r_published,
                            message_type="comment",
                            extra={
                                "video_id": video_id,
                                "comment_id": reply["id"],
                                "parent_id": top_comment_id,
                                "sender_avatar_url": r_snippet.get("authorProfileImageUrl", ""),
                            },
                        )
                    )

            page_token = body.get("nextPageToken")
            if not page_token:
                break

            # Newest-first ordering means a page that already reaches past the
            # cutoff has nothing newer behind it.
            if cutoff is not None and oldest_on_page is not None and oldest_on_page < cutoff:
                break

            if pages >= max_pages:
                # Not an error — a busy channel legitimately runs long. Worth
                # saying out loud because a channel that caps every poll is one
                # whose older comments only ever reach the inbox via the weekly
                # deep sweep, and one that caps the *sweep* has history no
                # comment poll will ever reach.
                logger.warning(
                    "YouTube comment poll hit the %d-page cap for channel %s (deep=%s)",
                    max_pages,
                    channel_id,
                    deep,
                )
                continuation = page_token
                break

        return YouTubeMessageBatch(messages, continuation)

    def _all_comment_replies(self, access_token: str, parent_id: str) -> list[dict]:
        """Fetch every reply when ``commentThreads.list`` embeds only a subset.

        This is used for initial imports and deep sweeps, not the frequent
        routine poll. The latter stays bounded by its thread-page allowance.
        """
        replies: list[dict] = []
        page_token: str | None = None
        while True:
            params = {"part": "snippet", "parentId": parent_id, "maxResults": 100}
            if page_token:
                params["pageToken"] = page_token
            self.last_call_quota_units += 1
            body = self._request("GET", f"{API_BASE}/comments", access_token=access_token, params=params).json()
            replies.extend(body.get("items", []))
            page_token = body.get("nextPageToken")
            if not page_token:
                return replies

    def reply_to_comment(self, access_token: str, comment_id: str, text: str, extra: dict | None = None) -> ReplyResult:
        """Reply to a comment. YouTube answers on the comments endpoint, so this is the same call."""
        return self.reply_to_message(access_token, comment_id, text, extra)

    def reply_to_message(
        self,
        access_token: str,
        message_id: str,
        text: str,
        extra: dict | None = None,
        *,
        human_agent: bool = False,
    ) -> ReplyResult:
        resp = self._request(
            "POST",
            f"{API_BASE}/comments",
            access_token=access_token,
            params={"part": "snippet"},
            json={
                "snippet": {
                    "parentId": message_id,
                    "textOriginal": text,
                }
            },
        )
        body = resp.json()
        return ReplyResult(platform_message_id=body.get("id", ""), extra=body)

    # ------------------------------------------------------------------
    # Error classification
    # ------------------------------------------------------------------

    def _error_for_response(self, response: httpx.Response, *, now: datetime | None = None) -> ProviderError:
        """Tell Google's 403s apart.

        Google answers a spent daily quota with **403**, not 429, so the base
        class's status-code check never recognised it and every quota failure
        arrived as a generic :class:`APIError` — indistinguishable from a
        permission refusal. That is how an exhausted quota came to tell healthy
        accounts to reconnect, and how the analytics sync kept hammering an API
        that had already said "not until tomorrow".

        A genuine permission 403 (``reason: "forbidden"`` /
        ``"insufficientPermissions"``) deliberately falls through to ``super()``
        and stays an ``APIError``, because that is what
        ``apps.analytics.tasks._is_insufficient_scope`` reads to flag the
        account for reconnect.

        ``now`` exists so both deadline branches below share one clock read.
        Two live reads can straddle Pacific midnight and land a day apart, and
        a caller that needs a pinned moment (a test, say) can supply it instead
        of patching this module's imports.
        """
        body = self._safe_json(response)
        reasons = google_error_reasons(body)
        now = now or datetime.now(UTC)
        scope = _quota_scope_for(str(response.url))

        if reasons & QUOTA_REASONS:
            return QuotaExceededError(
                f"{self.platform_name} daily quota exhausted ({scope} quota)",
                resets_at=next_google_quota_reset(now),
                quota_scope=scope,
                status_code=response.status_code,
                platform=self.platform_name,
                raw_response=body,
            )

        if reasons & THROTTLE_REASONS:
            return QuotaExceededError(
                f"{self.platform_name} request rate throttled ({scope} quota)",
                resets_at=now + _THROTTLE_COOLDOWN,
                quota_scope=scope,
                status_code=response.status_code,
                platform=self.platform_name,
                raw_response=body,
            )

        if response.status_code == 401 or (reasons & AUTH_REASONS):
            return TokenExpiredError(
                f"{self.platform_name} rejected the access token",
                status_code=response.status_code,
                platform=self.platform_name,
                raw_response=body,
            )

        return super()._error_for_response(response)

    # ------------------------------------------------------------------
    # Analytics
    # ------------------------------------------------------------------

    post_metrics_batch_size = _DATA_API_VIDEO_ID_CHUNK

    def get_post_metrics(self, access_token: str, post_id: str) -> PostMetrics:
        """Per-video counts from the YouTube Data API ``videos.list?part=statistics``.

        Only the counts the Data API exposes: views, likes, comments. Watch
        time, average view percentage, and shares are intentionally absent
        — those live on the Analytics API and are batched per channel by
        :meth:`get_post_analytics`.

        A video the API doesn't return — deleted, private, or never ours —
        yields an empty :class:`PostMetrics`, which is the contract callers of
        the single-post path have always relied on. The batch path reports the
        same situation by *omitting* the id instead; see
        :meth:`get_post_metrics_batch`.
        """
        return self.get_post_metrics_batch(access_token, [post_id]).get(post_id, PostMetrics())

    def get_post_metrics_batch(self, access_token: str, post_ids: list[str]) -> dict[str, PostMetrics]:
        """Per-video counts for many videos, 50 ids per request.

        Read from ``videos.batchGetStats``, whose daily bucket nothing else
        uses. Any id it does not answer with counts is asked again through
        ``videos.list`` (1 unit of the regular pool for up to 50 ids) before it
        is reported missing: the compliance check DELETES the post and comments
        of a missing video, and only ``videos.list`` is known to return the
        owner's private videos. A refused batch call falls back the same way.

        Videos the API omits (deleted, made private, not on this channel) are
        absent from the returned dict — never present with zeros, which would
        overwrite a real history with a flat line.
        """
        if not post_ids:
            return {}

        result: dict[str, PostMetrics] = {}
        for offset in range(0, len(post_ids), _DATA_API_VIDEO_ID_CHUNK):
            chunk = post_ids[offset : offset + _DATA_API_VIDEO_ID_CHUNK]
            try:
                items = self._video_items(access_token, _BATCH_STATS_URL, "id,statistics", chunk)
            except TokenExpiredError:
                raise
            except (ProviderError, httpx.HTTPError, ValueError) as exc:
                # A timeout or an unreadable answer counts too: ``videos.list``
                # may work, and an unconfirmed copy is deleted after 29 days.
                logger.warning("YouTube batchGetStats failed; asking videos.list instead: %s", exc)
                items = {}
            # An item without counts is no answer either.
            found = {video_id: stats for video_id, stats in items.items() if stats}
            unanswered = [video_id for video_id in dict.fromkeys(chunk) if video_id not in found]
            if unanswered:
                found.update(self._video_items(access_token, f"{API_BASE}/videos", "statistics", unanswered))
            for video_id, stats in found.items():
                result[video_id] = self._post_metrics_from_statistics(stats)
        return result

    def _video_items(self, access_token: str, url: str, part: str, video_ids: list[str]) -> dict[str, dict]:
        """Each returned video's ``statistics`` block, by id."""
        resp = self._request("GET", url, access_token=access_token, params={"part": part, "id": ",".join(video_ids)})
        return {
            item["id"]: item.get("statistics") or {} for item in resp.json().get("items", []) or [] if item.get("id")
        }

    @staticmethod
    def _post_metrics_from_statistics(stats: dict) -> PostMetrics:
        """Build :class:`PostMetrics` from one ``videos.list`` ``statistics`` block."""
        views = int(stats.get("viewCount", 0))
        likes = int(stats.get("likeCount", 0))
        comments = int(stats.get("commentCount", 0))
        return PostMetrics(
            video_views=views,
            likes=likes,
            comments=comments,
            engagements=likes + comments,
            extra={
                "favorite_count": int(stats.get("favoriteCount", 0)),
                "reported_metrics": {
                    key: float(stats[api_key])
                    for api_key, key in (("viewCount", "views"), ("likeCount", "likes"), ("commentCount", "comments"))
                    if api_key in stats
                },
            },
        )

    def get_comments_by_id(self, access_token, comment_ids):
        """Refresh retained comments, including replies and edited text."""
        result = {}
        for offset in range(0, len(comment_ids), 50):
            ids = comment_ids[offset : offset + 50]
            try:
                response = self._request(
                    "GET",
                    f"{API_BASE}/comments",
                    access_token=access_token,
                    params={"part": "snippet", "id": ",".join(ids), "textFormat": "plainText"},
                )
            except APIError as exc:
                if exc.status_code != 404:
                    raise
                # A single missing ID can fail the whole batch. Isolate it;
                # never delete every other comment based on that one 404.
                if len(ids) > 1:
                    split = len(ids) // 2
                    result.update(self.get_comments_by_id(access_token, ids[:split]))
                    result.update(self.get_comments_by_id(access_token, ids[split:]))
                continue
            result.update({item["id"]: item.get("snippet", {}) for item in response.json().get("items", [])})
        return result

    _CHANNEL_METRICS = {
        "views": "views",
        "likes": "likes",
        "comments": "comments",
        "shares": "shares",
        "estimatedMinutesWatched": "watch_time",
        "averageViewPercentage": "avg_view_pct",
        "subscribersGained": "subscribers",
    }

    def _channel_report(self, access_token, channel_id, start, end, *, daily=False):
        """Parse columns by name; only returned numeric cells are observations."""
        import math
        from datetime import date

        params = {
            "ids": f"channel=={channel_id}",
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "metrics": ",".join(self._CHANNEL_METRICS),
        }
        if daily:
            params.update(dimensions="day", sort="day", maxResults=200)
        result = []
        while True:
            body = self._request("GET", f"{ANALYTICS_BASE}/reports", access_token=access_token, params=params).json()
            columns = [h.get("name") for h in body.get("columnHeaders", [])]
            rows = body.get("rows", [])
            for cells in rows:
                record = dict(zip(columns, cells, strict=False))
                metrics = {}
                for api_key, key in self._CHANNEL_METRICS.items():
                    value = record.get(api_key)
                    if value is not None:
                        try:
                            number = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(number):
                            metrics[key] = number
                if daily:
                    if record.get("day"):
                        day = date.fromisoformat(record["day"])
                        if start <= day <= end:
                            result.append({"date": day, "metrics": metrics})
                else:
                    return metrics
            if not daily or len(rows) < 200:
                return result if daily else {}
            params["startIndex"] = params.get("startIndex", 1) + len(rows)

    def get_channel_daily_metrics(self, access_token, channel_id, start, end):
        return self._channel_report(access_token, channel_id, start, end, daily=True)

    def get_channel_period_metrics(self, access_token, channel_id, start, end):
        return self._channel_report(access_token, channel_id, start, end)

    def get_account_metrics(self, access_token: str, date_range: tuple[datetime, datetime]) -> AccountMetrics:
        """Channel-level metrics from the YouTube Analytics API.

        Fetches the metrics the YouTube Data API can't provide per-video:
        watch time, average view %, subscribers gained, and shares.
        Views/likes/comments come from per-post snapshots so the main page
        stays consistent with the per-post drawer; shares is the exception
        because ``videos.list?part=statistics`` exposes no shareCount field.

        Per-video equivalents of the channel-level watch-time / avg-view-% /
        shares triple come from :meth:`get_post_analytics`, which calls the
        same ``/reports`` endpoint with ``dimensions=video`` and the video
        IDs as a filter.

        Callers must pass a single-day ``date_range`` — Analytics returns one
        aggregated row across [startDate, endDate], and the sync layer writes
        it as a single day's snapshot. Larger ranges would silently collapse
        into one cell.

        Requires the ``yt-analytics.readonly`` scope. The YouTube Analytics
        API typically lags 1–2 days behind real-time.
        """
        start_date = date_range[0].date().isoformat()
        end_date = date_range[1].date().isoformat()
        resp = self._request(
            "GET",
            f"{ANALYTICS_BASE}/reports",
            access_token=access_token,
            params={
                "ids": "channel==MINE",
                "startDate": start_date,
                "endDate": end_date,
                "metrics": "estimatedMinutesWatched,averageViewPercentage,subscribersGained,shares",
            },
        )
        body = resp.json()
        headers = body.get("columnHeaders", [])
        rows = body.get("rows", [])
        if not rows or not rows[0]:
            return AccountMetrics()

        index = {col.get("name", ""): i for i, col in enumerate(headers)}
        row = rows[0]

        def _value_or_none(name: str) -> float | None:
            """Return float value if Analytics returned the column (even 0), else None.

            Distinguishes "metric not in the response" (None) from "metric
            returned 0" (0.0). Falsy-zero guards downstream incorrectly drop
            real 0-value days otherwise.
            """
            i = index.get(name)
            if i is None or i >= len(row) or row[i] is None:
                return None
            try:
                return float(row[i])
            except (TypeError, ValueError):
                return None

        extra: dict = {}
        for api_key, catalog_key in (
            ("estimatedMinutesWatched", "watch_time"),
            ("averageViewPercentage", "avg_view_pct"),
            ("subscribersGained", "subscribers"),
            ("shares", "shares"),
        ):
            v = _value_or_none(api_key)
            if v is not None:
                extra[catalog_key] = v
        return AccountMetrics(extra=extra)

    def get_post_analytics(
        self,
        access_token: str,
        post_ids: list[str],
        date_range: tuple[datetime, datetime],
        *,
        deadline: datetime | None = None,
    ) -> dict[str, PostMetrics]:
        """Per-video metrics from the YouTube Analytics API, batched.

        Returns ``{video_id: PostMetrics}`` populated with ``extra``:
        ``watch_time`` (estimatedMinutesWatched), ``avg_view_pct``
        (averageViewPercentage), and ``shares``. These are the per-video
        metrics the Data API v3 ``statistics`` part can't provide — the
        catalog keys match the ones :func:`apps.analytics.tasks._post_metrics_to_dict`
        reads from ``PostMetrics.extra`` via ``_GENERIC_POST_EXTRA_KEYS``.

        One ``/reports`` request covers every video in ``post_ids`` via
        ``dimensions=video`` and ``filters=video==<id>,<id>,...``. The
        endpoint caps the filter at 500 IDs per request, so longer inputs
        are split into multiple calls and merged.

        Videos that have no activity in the window are omitted from the
        Analytics response and will be absent from the returned dict —
        callers should treat that as "no data" rather than "all zeros".

        Requires the ``yt-analytics.readonly`` scope (same as
        :meth:`get_account_metrics`). The Analytics API typically lags
        1–2 days behind real-time.

        ``deadline`` stops between 500-video filter chunks and returns the
        partial result collected so far, allowing the hourly worker to resume
        the remaining videos on its next pass.
        """
        if not post_ids:
            return {}

        start_date = date_range[0].date().isoformat()
        end_date = date_range[1].date().isoformat()
        result: dict[str, PostMetrics] = {}

        for offset in range(0, len(post_ids), _ANALYTICS_VIDEO_FILTER_CHUNK):
            if deadline is not None and datetime.now(UTC) >= deadline:
                logger.warning("YouTube Analytics post metrics stopped at the task deadline")
                break
            chunk = post_ids[offset : offset + _ANALYTICS_VIDEO_FILTER_CHUNK]
            resp = self._request(
                "GET",
                f"{ANALYTICS_BASE}/reports",
                access_token=access_token,
                params={
                    "ids": "channel==MINE",
                    "startDate": start_date,
                    "endDate": end_date,
                    "metrics": "estimatedMinutesWatched,averageViewPercentage,shares",
                    "dimensions": "video",
                    "filters": f"video=={','.join(chunk)}",
                },
            )
            body = resp.json()
            headers = body.get("columnHeaders", []) or []
            rows = body.get("rows", []) or []
            index = {col.get("name", ""): i for i, col in enumerate(headers)}
            video_idx = index.get("video")
            if video_idx is None:
                continue

            # API column → indexes used below. Pre-computed once per chunk so
            # the inner row loop is a flat lookup. Same semantics as the
            # closure in ``get_account_metrics``: missing column → key
            # omitted; present column with a 0 → 0 is preserved (not dropped
            # as falsy).
            watch_idx = index.get("estimatedMinutesWatched")
            avp_idx = index.get("averageViewPercentage")
            shares_idx = index.get("shares")

            for row in rows:
                if video_idx >= len(row):
                    continue
                video_id = row[video_idx]
                if not video_id:
                    continue

                extra: dict = {}
                for catalog_key, i in (("watch_time", watch_idx), ("avg_view_pct", avp_idx)):
                    if i is None or i >= len(row) or row[i] is None:
                        continue
                    try:
                        extra[catalog_key] = float(row[i])
                    except (TypeError, ValueError):
                        continue

                # ``shares`` has a dedicated ``PostMetrics`` field; the catalog
                # mapper (``_post_metrics_to_dict``) reads it from there, not
                # from ``extra``. Cast to int to match the field type.
                shares_value: int | None = None
                if shares_idx is not None and shares_idx < len(row) and row[shares_idx] is not None:
                    try:
                        shares_value = int(float(row[shares_idx]))
                    except (TypeError, ValueError):
                        shares_value = None

                if extra or shares_value is not None:
                    if shares_value is not None:
                        extra["reported_metrics"] = {"shares": shares_value}
                    result[video_id] = PostMetrics(shares=shares_value or 0, extra=extra)
        return result

    # ------------------------------------------------------------------
    # Token management
    # ------------------------------------------------------------------

    def revoke_token(self, access_token: str) -> bool:
        try:
            self._request(
                "POST",
                REVOKE_URL,
                data={"token": access_token},
                timeout=5,
            )
            return True
        except Exception:
            logger.warning("YouTube revocation deferred; retry via encrypted outbox")
            return False
