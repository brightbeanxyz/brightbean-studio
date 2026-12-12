"""Optional Instagram session provider implemented with instagrapi.

This is separate from the Meta Graph API provider in ``providers.instagram``.
It uses instagrapi's private mobile API and session authentication
(username/password + optional 2FA code).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .base import SocialProvider
from .exceptions import APIError, InstagramLoginError, MessagingError, OAuthError, PublishError
from .meta_messaging import InstagramMessageBatch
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
MAX_MEDIA_DOWNLOAD_BYTES = 100 * 1024 * 1024

_INSTAGRAM_LOGIN_DIAGNOSES = (
    (
        ("BadPassword",),
        "IG_PASSWORD_REJECTED",
        "Instagram rejected the password. Verify it in the official Instagram app; if it works there, complete any security prompt and try again.",
    ),
    (
        ("BadCredentials",),
        "IG_CREDENTIALS_REJECTED",
        "Instagram rejected the username/password combination. Check both fields and confirm you can sign in through Instagram's official app or website.",
    ),
    (
        ("UserNotFound",),
        "IG_USERNAME_NOT_FOUND",
        "Instagram could not find that username. Check the username (without @) and try again.",
    ),
    (
        ("TwoFactorRequired",),
        "IG_2FA_REQUIRED",
        "Instagram requires two-factor verification. Enter the current code from your authenticator or SMS and try again.",
    ),
    (
        (
            "ChallengeRequired",
            "ChallengeRedirection",
            "ChallengeSelfieCaptcha",
            "ChallengeUnknownStep",
            "CaptchaChallengeRequired",
            "RecaptchaChallengeForm",
            "SubmitPhoneNumberForm",
            "SelectContactPointRecoveryForm",
            "LegacyForceSetNewPasswordForm",
        ),
        "IG_SECURITY_CHECKPOINT",
        "Instagram requires an account security check before allowing this login. Open Instagram in the official app or website, complete the prompt, then try again.",
    ),
    (
        ("PleaseWaitFewMinutes", "RateLimitError", "ClientThrottledError"),
        "IG_RATE_LIMITED",
        "Instagram is temporarily limiting login attempts. Wait before retrying; repeated attempts can extend the block.",
    ),
    (
        ("FeedbackRequired", "SentryBlock", "ProxyAddressIsBlocked", "AgeEligibilityError"),
        "IG_ACCOUNT_RESTRICTED",
        "Instagram blocked this login for a security or account restriction. Review alerts in the official app and try again later.",
    ),
    (
        ("ClientConnectionError", "ClientRequestTimeout", "ClientIncompleteReadError"),
        "IG_NETWORK_ERROR",
        "BrightBean couldn't reach Instagram. Check the server's connection and try again.",
    ),
)


def _diagnose_instagram_login_error(exc: Exception, exception_module: Any) -> InstagramLoginError:
    """Convert private-library exceptions to safe, actionable UI copy."""
    for exception_names, code, message in _INSTAGRAM_LOGIN_DIAGNOSES:
        exception_types = tuple(
            error_type
            for name in exception_names
            if isinstance((error_type := getattr(exception_module, name, None)), type)
        )
        if exception_types and isinstance(exc, exception_types):
            return InstagramLoginError(code, message)
    return InstagramLoginError(
        "IG_LOGIN_UNKNOWN",
        "Instagram login failed for an unrecognized reason. Sign in through Instagram's official app first; if it keeps failing, contact support with code IG_LOGIN_UNKNOWN.",
    )


def _import_instagrapi() -> Any:
    """Lazy-import instagrapi so environments without it can still import the module."""
    try:
        import instagrapi

        return instagrapi
    except ImportError as exc:
        raise ImportError(
            "instagrapi is required for InstagramSessionProvider. Install it with: pip install instagrapi"
        ) from exc


class InstagramSessionProvider(SocialProvider):
    """Instagram session provider backed by ``instagrapi.Client``."""

    # The private API returns current totals, not date-bounded account insights.
    account_metrics_supports_date_range = False
    # The private API has no webhook subscription endpoint; inbox updates are polled.
    webhooks_supported = False

    def __init__(self, credentials: dict | None = None):
        super().__init__(credentials)

    @property
    def platform_name(self) -> str:
        return "Instagram"

    @property
    def auth_type(self) -> AuthType:
        return AuthType.SESSION

    @property
    def max_caption_length(self) -> int:
        return 2200

    @property
    def supported_post_types(self) -> list[PostType]:
        return [PostType.IMAGE, PostType.VIDEO, PostType.REEL, PostType.CAROUSEL, PostType.STORY]

    @property
    def supported_media_types(self) -> list[MediaType]:
        return [MediaType.JPEG, MediaType.PNG, MediaType.MP4, MediaType.MOV]

    @property
    def required_scopes(self) -> list[str]:
        return []

    @property
    def rate_limits(self) -> RateLimitConfig:
        return RateLimitConfig(requests_per_hour=200)

    # ------------------------------------------------------------------
    # Authentication / Session Management
    # ------------------------------------------------------------------

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        raise OAuthError("Instagram uses username/password session login, not OAuth.")

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        raise OAuthError("Instagram uses username/password session login, not OAuth.")

    def create_session(self, username: str, password: str, verification_code: str = "") -> OAuthTokens:
        """Authenticate with Instagram username/password and return serialized session tokens."""
        ig = _import_instagrapi()
        cl = ig.Client()
        try:
            cl.login(username, password, verification_code=verification_code or "")
        except Exception as exc:
            # Exception messages can contain request data; map only by type and
            # never echo or log the library's raw payload.
            error = _diagnose_instagram_login_error(exc, getattr(ig, "exceptions", None))
            logger.warning(
                "Instagram session login failed (code=%s, exception_type=%s)",
                error.code,
                type(exc).__name__,
            )
            raise error from None

        session_json = json.dumps(cl.get_settings())
        return OAuthTokens(
            access_token=session_json,
            refresh_token="",
            expires_in=None,
            token_type="Session",
        )

    def refresh_token(self, access_token: str) -> OAuthTokens:
        """Validate and re-serialize the instagrapi session."""
        cl = self._get_client(access_token)
        try:
            cl.account_info()
        except Exception:
            raise OAuthError("Instagram session refresh failed. Reconnect the account.") from None
        return OAuthTokens(
            access_token=json.dumps(cl.get_settings()),
            refresh_token="",
            expires_in=None,
            token_type="Session",
        )

    def _get_client(self, access_token: str) -> Any:
        """Instantiate an ``instagrapi.Client`` from a serialized session JSON string."""
        ig = _import_instagrapi()
        cl = ig.Client()
        try:
            settings = json.loads(access_token)
            if isinstance(settings, dict):
                cl.set_settings(settings)
            else:
                raise ValueError("Session settings must be a JSON object")
        except Exception as exc:
            raise OAuthError(f"Invalid Instagram session token: {exc}") from exc
        return cl

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------

    def get_profile(self, access_token: str) -> AccountProfile:
        cl = self._get_client(access_token)
        try:
            info = cl.account_info()
        except Exception as exc:
            raise APIError(f"Failed to fetch Instagram profile: {exc}") from exc

        return AccountProfile(
            platform_id=str(info.pk),
            name=info.full_name or info.username,
            handle=info.username,
            avatar_url=str(getattr(info, "profile_pic_url", "") or ""),
            follower_count=getattr(info, "follower_count", 0) or 0,
        )

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_media_url(url: str) -> None:
        """Reject non-HTTPS and private-network destinations to limit SSRF exposure."""
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise PublishError("Instagram media URL must use HTTPS and a public hostname.")
        try:
            addresses = {
                result[4][0]
                for result in socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
            }
        except OSError as exc:
            raise PublishError("Could not resolve the Instagram media URL host.") from exc
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise PublishError("Instagram media URL cannot target a private or reserved address.")

    def _resolve_media_files(self, content: PublishContent, tmp_dir: Path) -> list[Path]:
        """Return local paths or safely stream hosted media under a strict size limit."""
        if content.media_files:
            return [Path(p) for p in content.media_files]

        paths: list[Path] = []
        for idx, url in enumerate(content.media_urls):
            self._validate_media_url(url)
            suffix = Path(urlsplit(url).path).suffix or ".jpg"
            dest = tmp_dir / f"media_{idx}{suffix}"
            try:
                with httpx.Client(timeout=60.0, follow_redirects=False) as http, http.stream("GET", url) as resp:
                    resp.raise_for_status()
                    length = resp.headers.get("content-length")
                    if length and int(length) > MAX_MEDIA_DOWNLOAD_BYTES:
                        raise PublishError("Instagram media exceeds the 100 MiB upload limit.")
                    size = 0
                    with dest.open("wb") as output:
                        for chunk in resp.iter_bytes():
                            size += len(chunk)
                            if size > MAX_MEDIA_DOWNLOAD_BYTES:
                                raise PublishError("Instagram media exceeds the 100 MiB upload limit.")
                            output.write(chunk)
            except PublishError:
                raise
            except (httpx.HTTPError, OSError, ValueError) as exc:
                raise PublishError(f"Failed to download Instagram media: {exc}") from exc
            paths.append(dest)
        return paths

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        if not content.media_files and not content.media_urls:
            raise PublishError("Instagram posts require at least one image or video.", retryable=False)

        cl = self._get_client(access_token)
        caption = content.text or ""

        try:
            with tempfile.TemporaryDirectory() as tmp:
                files = self._resolve_media_files(content, Path(tmp))
                if not files:
                    raise PublishError("No media files resolved for Instagram post.", retryable=False)

                if content.post_type == PostType.CAROUSEL or len(files) > 1:
                    media = cl.album_upload(files, caption=caption)
                elif content.post_type == PostType.REEL:
                    media = cl.clip_upload(files[0], caption=caption)
                elif content.post_type == PostType.VIDEO:
                    media = cl.video_upload(files[0], caption=caption)
                elif content.post_type == PostType.STORY:
                    if files[0].suffix.lower() in {".mp4", ".mov", ".m4v"}:
                        media = cl.video_upload_to_story(files[0], caption=caption)
                    else:
                        media = cl.photo_upload_to_story(files[0], caption=caption)
                else:
                    media = cl.photo_upload(files[0], caption=caption)
        except PublishError:
            raise
        except Exception as exc:
            raise PublishError(f"Failed to publish Instagram post: {exc}") from exc

        code = getattr(media, "code", None)
        url = f"https://www.instagram.com/p/{code}/" if code else ""
        return PublishResult(
            platform_post_id=str(media.pk),
            url=url,
        )

    # ------------------------------------------------------------------
    # Comments
    # ------------------------------------------------------------------

    def publish_comment(self, access_token: str, post_id: str, text: str) -> CommentResult:
        cl = self._get_client(access_token)
        try:
            comment = cl.media_comment(post_id, text)
        except Exception as exc:
            raise APIError(f"Failed to publish Instagram comment: {exc}") from exc
        return CommentResult(platform_comment_id=str(comment.pk))

    def find_own_comment(self, access_token: str, post_id: str, text: str) -> str | None:
        cl = self._get_client(access_token)
        try:
            me = cl.account_info()
            comments = cl.media_comments(post_id, amount=50)
        except Exception as exc:
            raise APIError(f"Failed to search Instagram comments: {exc}") from exc

        for comment in comments:
            user = getattr(comment, "user", None)
            if user and str(getattr(user, "pk", "")) == str(me.pk) and comment.text == text:
                return str(comment.pk)
        return None

    # ------------------------------------------------------------------
    # Analytics / Metrics
    # ------------------------------------------------------------------

    def get_post_metrics(self, access_token: str, post_id: str) -> PostMetrics:
        cl = self._get_client(access_token)
        try:
            info = cl.media_info(post_id)
        except Exception as exc:
            raise APIError(f"Failed to fetch Instagram post metrics: {exc}") from exc

        return PostMetrics(
            likes=getattr(info, "like_count", 0) or 0,
            comments=getattr(info, "comment_count", 0) or 0,
            impressions=getattr(info, "view_count", 0) or 0,
            reach=0,
            shares=0,
        )

    def get_account_metrics(self, access_token: str, date_range: tuple[datetime, datetime]) -> AccountMetrics:
        cl = self._get_client(access_token)
        try:
            info = cl.account_info()
        except Exception as exc:
            raise APIError(f"Failed to fetch Instagram account metrics: {exc}") from exc

        return AccountMetrics(
            followers=getattr(info, "follower_count", 0) or 0,
            extra={
                "following": getattr(info, "following_count", 0) or 0,
                "posts_count": getattr(info, "media_count", 0) or 0,
            },
        )

    # ------------------------------------------------------------------
    # Inbox / Messaging
    # ------------------------------------------------------------------

    def get_messages(self, access_token: str, since: datetime | None = None) -> InstagramMessageBatch:
        cl = self._get_client(access_token)
        results: list[InboxMessage] = []
        failures: list[str] = []

        poll_state = self.credentials.get("instagram_dm_poll_state") or {}
        cursor = poll_state.get("thread_cursor") if isinstance(poll_state, dict) else None
        next_cursor = None
        try:
            threads, next_cursor = cl.direct_threads_chunk(cursor=cursor)
            for thread in threads:
                thread_id = str(getattr(thread, "id", ""))
                users_by_id = {str(u.pk): u.username for u in getattr(thread, "users", [])}
                for msg in getattr(thread, "messages", []):
                    ts = getattr(msg, "timestamp", None)
                    if since and ts and ts.replace(tzinfo=UTC) <= since.replace(tzinfo=UTC):
                        continue
                    sender_id = str(getattr(msg, "user_id", ""))
                    results.append(
                        InboxMessage(
                            platform_message_id=str(msg.id),
                            sender_id=sender_id,
                            sender_name=users_by_id.get(sender_id, sender_id),
                            text=getattr(msg, "text", "") or "",
                            timestamp=ts or datetime.now(UTC),
                            message_type="dm",
                            extra={"thread_id": thread_id, "sender_id": sender_id},
                        )
                    )
        except Exception as exc:
            failures.append("direct messages")
            logger.warning("Failed to fetch Instagram direct messages: %s", exc)

        try:
            me = cl.account_info()
            medias = cl.user_medias(me.pk, amount=10)
            for media in medias:
                media_id = str(media.pk)
                comments = cl.media_comments(media_id, amount=20)
                for comment in comments:
                    ts = getattr(comment, "created_at_utc", None)
                    if since and ts and ts.replace(tzinfo=UTC) <= since.replace(tzinfo=UTC):
                        continue
                    user = getattr(comment, "user", None)
                    sender_id = str(getattr(user, "pk", "")) if user else ""
                    sender_name = getattr(user, "username", sender_id) if user else ""
                    results.append(
                        InboxMessage(
                            platform_message_id=str(comment.pk),
                            sender_id=sender_id,
                            sender_name=sender_name,
                            text=getattr(comment, "text", "") or "",
                            timestamp=ts or datetime.now(UTC),
                            message_type="comment",
                            extra={"media_id": media_id},
                        )
                    )
        except Exception as exc:
            failures.append("media comments")
            logger.warning("Failed to fetch Instagram media comments: %s", exc)

        if len(failures) == 2:
            raise APIError("Failed to fetch Instagram inbox messages and comments.")
        next_state = None if failures else ({"thread_cursor": next_cursor} if next_cursor else {})
        return InstagramMessageBatch(results, poll_state=next_state)

    def reply_to_message(
        self,
        access_token: str,
        message_id: str,
        text: str,
        extra: dict | None = None,
        *,
        human_agent: bool = False,
    ) -> ReplyResult:
        """Send a DM reply; ``human_agent`` is accepted for shared API compatibility."""
        cl = self._get_client(access_token)
        extra = extra or {}
        thread_id = extra.get("thread_id")
        sender_id = extra.get("sender_id")

        try:
            if thread_id:
                sent = cl.direct_send(text, thread_ids=[thread_id])
            elif sender_id:
                sent = cl.direct_send(text, user_ids=[int(sender_id)])
            else:
                raise MessagingError("thread_id or sender_id is required to reply to an Instagram DM.")
        except MessagingError:
            raise
        except Exception as exc:
            raise MessagingError(f"Failed to send Instagram DM reply: {exc}") from exc

        return ReplyResult(platform_message_id=str(getattr(sent, "id", message_id)))

    def reply_to_comment(
        self,
        access_token: str,
        comment_id: str,
        text: str,
        extra: dict | None = None,
    ) -> ReplyResult:
        cl = self._get_client(access_token)
        media_id = (extra or {}).get("media_id")
        if not media_id:
            raise MessagingError("media_id is required in extra to reply to an Instagram comment.")
        try:
            comment = cl.media_comment(media_id, text, replied_to_comment_id=comment_id)
        except Exception as exc:
            raise MessagingError(f"Failed to reply to Instagram comment: {exc}") from exc
        return ReplyResult(platform_message_id=str(comment.pk))

    # ------------------------------------------------------------------
    # Token revocation & Webhooks
    # ------------------------------------------------------------------

    def revoke_token(self, access_token: str) -> bool:
        try:
            cl = self._get_client(access_token)
            return bool(cl.logout())
        except Exception:
            return False

    def subscribe_webhooks(self, access_token: str, account_id: str) -> bool:
        return False

    def unsubscribe_webhooks(self, access_token: str, account_id: str) -> bool:
        return False
