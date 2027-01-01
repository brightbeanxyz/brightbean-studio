"""Discord provider: posts to one channel through an incoming webhook.

Connecting uses Discord's ``webhook.incoming`` OAuth2 flow. The person picks a
server and a channel on Discord's own consent screen, and the token response
carries a webhook for that channel. The webhook's id and token are the whole
credential: every later call (post, check, rename, delete) addresses the
webhook directly and needs no bot and no user token.

What that buys and what it costs:

* A webhook can always post to its channel, whatever the channel's role
  permissions, so there is no "missing permission" class of publish failure.
* It can only post. There is nothing to read back (no inbox, no analytics),
  and Discord never tells us the channel's name, so the connect flow asks for
  it once.
* Publishing an announcement to the servers that follow the channel needs a
  bot, which this provider deliberately does not have.

API reference: https://discord.com/developers/docs/resources/webhook
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import math
import mimetypes
import os
import re
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from .base import SocialProvider
from .exceptions import APIError, OAuthError, ProviderError, PublishError, RateLimitError, TokenExpiredError
from .types import (
    AccountProfile,
    AuthType,
    MediaType,
    OAuthTokens,
    PostType,
    PublishContent,
    PublishResult,
    RateLimitConfig,
)

logger = logging.getLogger(__name__)

API_BASE = "https://discord.com/api/v10"
AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
TOKEN_URL = f"{API_BASE}/oauth2/token"
CDN_BASE = "https://cdn.discordapp.com"
CHANNEL_URL = "https://discord.com/channels"

# ``webhook.incoming`` is what creates the webhook. ``guilds`` is asked for only
# so the server's name and icon can be read once, while connecting: Discord's
# token response names the server and the channel by id alone.
SCOPE_WEBHOOK = "webhook.incoming"
SCOPE_GUILDS = "guilds"

MAX_MESSAGE_LENGTH = 2000
MAX_ATTACHMENTS = 10
MAX_THREAD_NAME_LENGTH = 100
MAX_WEBHOOK_NAME_LENGTH = 80
# Discord's documented default for one attachment. Boosted servers allow more,
# and Discord does not tell a webhook which tier it is on, so this is only used
# to word the error when Discord refuses an upload.
DEFAULT_ATTACHMENT_LIMIT_MB = 20

# Message flags (https://discord.com/developers/docs/resources/message#message-object-message-flags).
FLAG_SUPPRESS_EMBEDS = 1 << 2
FLAG_SUPPRESS_NOTIFICATIONS = 1 << 12

# Discord JSON error codes this provider reads.
CODE_UNKNOWN_WEBHOOK = 10015
CODE_INVALID_WEBHOOK_TOKEN = 50027
CODE_REQUEST_TOO_LARGE = 40005
CODE_FORUM_NEEDS_THREAD = 220001
CODE_FORUM_NEEDS_TAG = 40067

# Uploads are sent in one request with the message, so the timeout has to cover
# the largest file a boosted server accepts on a slow uplink.
UPLOAD_TIMEOUT = 300.0

_SNOWFLAKE_RE = re.compile(r"^\d{5,25}$")
_WEBHOOK_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.\-]{20,200}$")
# Discord refuses a webhook name containing either word.
_FORBIDDEN_NAME_WORDS = ("discord", "clyde")

WEBHOOK_GONE_MESSAGE = (
    "This Discord channel's connection no longer exists: the webhook was removed in Discord. "
    "Reconnect the channel to post to it again."
)


@dataclass(frozen=True)
class WebhookRef:
    """A channel's webhook, as stored in ``SocialAccount.oauth_access_token``.

    Encoded as ``guild_id:channel_id:webhook_id:webhook_token``. The two leading
    ids are not secrets and Discord would hand them back on request; they ride
    along so a published message can be linked to without a second API call.
    """

    webhook_id: str
    token: str
    channel_id: str = ""
    guild_id: str = ""

    def encode(self) -> str:
        return f"{self.guild_id}:{self.channel_id}:{self.webhook_id}:{self.token}"

    @classmethod
    def parse(cls, value: str) -> WebhookRef:
        """Decode a stored credential, refusing anything that is not one.

        The parts are interpolated into request URLs, so each is checked against
        the shape Discord issues rather than trusted because it came from our
        own database.
        """
        parts = (value or "").split(":")
        if len(parts) != 4:
            raise TokenExpiredError(WEBHOOK_GONE_MESSAGE, platform="Discord", retryable=False)
        guild_id, channel_id, webhook_id, token = parts
        if not _SNOWFLAKE_RE.match(webhook_id) or not _WEBHOOK_TOKEN_RE.match(token):
            raise TokenExpiredError(WEBHOOK_GONE_MESSAGE, platform="Discord", retryable=False)
        return cls(
            webhook_id=webhook_id,
            token=token,
            channel_id=channel_id if _SNOWFLAKE_RE.match(channel_id) else "",
            guild_id=guild_id if _SNOWFLAKE_RE.match(guild_id) else "",
        )

    @property
    def url(self) -> str:
        return f"{API_BASE}/webhooks/{self.webhook_id}/{self.token}"

    @property
    def channel_url(self) -> str:
        if not self.guild_id or not self.channel_id:
            return ""
        return f"{CHANNEL_URL}/{self.guild_id}/{self.channel_id}"


def clean_webhook_name(name: str) -> str:
    """Trim ``name`` to something Discord accepts as a webhook name, or ""."""
    cleaned = " ".join((name or "").split())[:MAX_WEBHOOK_NAME_LENGTH].strip()
    lowered = cleaned.lower()
    if not cleaned or any(word in lowered for word in _FORBIDDEN_NAME_WORDS):
        return ""
    return cleaned


def guild_icon_url(guild_id: str, icon_hash: str | None, size: int = 128) -> str:
    """CDN URL of a server's icon, or "" when it has none."""
    if not guild_id or not icon_hash or not re.match(r"^[A-Za-z0-9_]+$", icon_hash):
        return ""
    return f"{CDN_BASE}/icons/{guild_id}/{icon_hash}.png?size={size}"


def webhook_avatar_url(webhook_id: str, avatar_hash: str | None, size: int = 128) -> str:
    """CDN URL of a webhook's own avatar, or "" when it uses the default."""
    if not webhook_id or not avatar_hash or not re.match(r"^[A-Za-z0-9_]+$", avatar_hash):
        return ""
    return f"{CDN_BASE}/avatars/{webhook_id}/{avatar_hash}.png?size={size}"


class DiscordProvider(SocialProvider):
    """Discord channel publishing through an incoming webhook."""

    @property
    def platform_name(self) -> str:
        return "Discord"

    @property
    def auth_type(self) -> AuthType:
        return AuthType.OAUTH2

    @property
    def max_caption_length(self) -> int:
        return MAX_MESSAGE_LENGTH

    @property
    def supported_post_types(self) -> list[PostType]:
        return [PostType.TEXT, PostType.IMAGE, PostType.VIDEO, PostType.CAROUSEL, PostType.LINK]

    @property
    def supported_media_types(self) -> list[MediaType]:
        return [MediaType.JPEG, MediaType.PNG, MediaType.GIF, MediaType.WEBP, MediaType.MP4, MediaType.MOV]

    @property
    def required_scopes(self) -> list[str]:
        return [SCOPE_WEBHOOK, SCOPE_GUILDS]

    @property
    def rate_limits(self) -> RateLimitConfig:
        # A webhook takes about 30 messages a minute. Nothing scheduled by hand
        # comes near it; the figures keep a runaway caller polite.
        return RateLimitConfig(requests_per_hour=1000, requests_per_day=10000, publish_per_day=500)

    # ------------------------------------------------------------------
    # OAuth
    # ------------------------------------------------------------------

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        params = {
            "response_type": "code",
            "client_id": self.credentials.get("client_id", ""),
            "scope": " ".join(self.required_scopes),
            "state": state,
            "redirect_uri": redirect_uri,
        }
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        """Trade the code for the channel's webhook.

        The returned ``access_token`` is the encoded webhook, not Discord's user
        token. That user token is only good for reading the server's name (see
        ``profile_from_grant``) and is never stored, so the account carries no
        refresh token and no expiry: a webhook lasts until someone deletes it.
        """
        try:
            resp = self._request(
                "POST",
                TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": self.credentials.get("client_id", ""),
                    "client_secret": self.credentials.get("client_secret", ""),
                },
            )
        except APIError as exc:
            raise OAuthError(
                f"Discord refused the authorization code (HTTP {exc.status_code})",
                platform=self.platform_name,
                raw_response=exc.raw_response,
            ) from exc

        data = resp.json()
        webhook = data.get("webhook") if isinstance(data, dict) else None
        if not isinstance(webhook, dict) or not webhook.get("id") or not webhook.get("token"):
            raise OAuthError(
                "Discord's response carried no webhook. Choose a channel on Discord's screen and try again.",
                platform=self.platform_name,
            )

        ref = WebhookRef(
            webhook_id=str(webhook["id"]),
            token=str(webhook["token"]),
            channel_id=str(webhook.get("channel_id") or ""),
            guild_id=str(webhook.get("guild_id") or ""),
        )
        # Round-trip it now, so a shape we could not read back later fails the
        # connect instead of the first scheduled post.
        WebhookRef.parse(ref.encode())
        return OAuthTokens(
            access_token=ref.encode(),
            refresh_token=None,
            expires_in=None,
            scope=data.get("scope"),
            raw_response=data,
        )

    def profile_from_grant(self, tokens: OAuthTokens) -> AccountProfile:
        """The profile to store when a channel is first connected.

        Named after the server, with the server's icon, because that is all
        Discord reveals; the connect flow asks for the channel's name next. The
        lookup is best-effort: a connection without a name still posts.
        """
        ref = WebhookRef.parse(tokens.access_token)
        raw = tokens.raw_response if isinstance(tokens.raw_response, dict) else {}
        guild = self._find_guild(str(raw.get("access_token") or ""), ref.guild_id)
        guild_name = str(guild.get("name") or "").strip()
        icon_url = guild_icon_url(ref.guild_id, guild.get("icon"))
        return AccountProfile(
            platform_id=ref.channel_id or ref.webhook_id,
            name=guild_name or "Discord server",
            handle=None,
            avatar_url=icon_url or None,
            extra={
                "guild_id": ref.guild_id,
                "channel_id": ref.channel_id,
                "webhook_id": ref.webhook_id,
                # "" when the lookup failed, so a caller can tell a real name
                # from the placeholder above.
                "guild_name": guild_name,
                "guild_icon_url": icon_url,
            },
        )

    def _find_guild(self, user_access_token: str, guild_id: str) -> dict:
        """The server ``guild_id`` as the authorizing user sees it, or {}."""
        if not user_access_token or not guild_id:
            return {}
        try:
            resp = self._request(
                "GET",
                f"{API_BASE}/users/@me/guilds",
                access_token=user_access_token,
                params={"limit": 200},
            )
            guilds = resp.json()
        except (ProviderError, httpx.HTTPError, ValueError):
            logger.warning("Discord: could not read the server's name while connecting", exc_info=True)
            return {}
        if not isinstance(guilds, list):
            return {}
        for guild in guilds:
            if isinstance(guild, dict) and str(guild.get("id")) == guild_id:
                return guild
        return {}

    # ------------------------------------------------------------------
    # Profile and webhook management
    # ------------------------------------------------------------------

    def get_webhook(self, access_token: str, *, timeout: float | None = None) -> dict:
        """The webhook as Discord has it now. Raises if it was deleted."""
        ref = WebhookRef.parse(access_token)
        try:
            if timeout is None:
                return self._request("GET", ref.url).json()
            return self._request("GET", ref.url, timeout=timeout).json()
        except APIError as exc:
            if self._webhook_is_gone(exc):
                raise TokenExpiredError(
                    WEBHOOK_GONE_MESSAGE,
                    status_code=exc.status_code,
                    platform=self.platform_name,
                    raw_response=exc.raw_response,
                    retryable=False,
                ) from exc
            raise

    def get_profile(self, access_token: str) -> AccountProfile:
        """Check the webhook still exists.

        Used as the periodic health check. The name, handle and avatar are left
        empty on purpose: they belong to the server and the channel, which a
        webhook cannot read, and the health check keeps the stored values when
        these come back empty. Raises only when the webhook is gone or refused.
        """
        ref = WebhookRef.parse(access_token)
        try:
            data = self.get_webhook(access_token)
        except (ProviderError, httpx.HTTPError) as exc:
            # The health check marks an account as broken on any error and does
            # not look at a broken account again, so only a webhook Discord
            # says is gone may fail it. An outage or a rate limit leaves the
            # webhook as valid as it was.
            status = getattr(exc, "status_code", None) or 0
            refused = isinstance(exc, APIError) and 400 <= status < 500
            if refused or (isinstance(exc, ProviderError) and not exc.retryable):
                raise
            logger.warning("Discord: webhook check skipped, Discord did not answer (%s)", type(exc).__name__)
            data = {}
        return AccountProfile(
            platform_id=str(data.get("channel_id") or ref.channel_id or ref.webhook_id),
            name="",
            handle=None,
            avatar_url=None,
            extra={
                "guild_id": str(data.get("guild_id") or ref.guild_id),
                "webhook_id": ref.webhook_id,
                "webhook_name": data.get("name") or "",
                "webhook_avatar_url": webhook_avatar_url(ref.webhook_id, data.get("avatar")),
            },
        )

    def update_webhook(self, access_token: str, *, name: str | None = None, avatar: bytes | None = None) -> dict:
        """Set the name and picture the webhook's messages appear under.

        ``avatar`` is the image's bytes (PNG, JPEG or GIF). Either argument may
        be left out to keep what Discord has.
        """
        ref = WebhookRef.parse(access_token)
        payload: dict = {}
        if name is not None:
            cleaned = clean_webhook_name(name)
            if not cleaned:
                raise ValueError("Discord does not allow that name. Avoid the words “Discord” and “Clyde”.")
            payload["name"] = cleaned
        if avatar:
            payload["avatar"] = _image_data_uri(avatar)
        if not payload:
            return {}
        return self._request("PATCH", ref.url, json=payload).json()

    def fetch_image(self, url: str, max_bytes: int = 8 * 1024 * 1024) -> bytes | None:
        """Download an image from Discord's CDN, or None if it cannot be had."""
        if not url.startswith(f"{CDN_BASE}/"):
            return None
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(url)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200 or not resp.content or len(resp.content) > max_bytes:
            return None
        return resp.content

    def revoke_token(self, access_token: str) -> bool:
        """Delete the webhook, which is the whole of our access to the channel."""
        try:
            ref = WebhookRef.parse(access_token)
            self._request("DELETE", ref.url)
            return True
        except APIError as exc:
            # Already deleted on Discord's side: the access is gone either way.
            return self._webhook_is_gone(exc)
        except (ProviderError, httpx.HTTPError):
            return False

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        """Send one message to the channel, with up to ten attachments."""
        ref = WebhookRef.parse(access_token)
        extra = content.extra if isinstance(content.extra, dict) else {}

        text = (content.text or "").strip()
        if len(text) > MAX_MESSAGE_LENGTH:
            raise PublishError(
                f"Discord messages can be up to {MAX_MESSAGE_LENGTH:,} characters. This one has {len(text):,}.",
                platform=self.platform_name,
                retryable=False,
            )
        files = list(content.media_files or [])
        if len(files) > MAX_ATTACHMENTS:
            raise PublishError(
                f"Discord allows up to {MAX_ATTACHMENTS} attachments on a message. This post has {len(files)}.",
                platform=self.platform_name,
                retryable=False,
            )
        if not text and not files:
            raise PublishError(
                "Discord needs some text or at least one attachment.",
                platform=self.platform_name,
                retryable=False,
            )

        payload: dict = {
            "content": text,
            # Discord's own default for a webhook is user mentions only. The
            # wider set is opt-in per post, because a webhook can ping
            # @everyone whatever the channel's permissions say.
            "allowed_mentions": {
                "parse": ["users", "roles", "everyone"] if extra.get("discord_allow_mentions") else ["users"]
            },
        }
        flags = 0
        if extra.get("discord_silent"):
            flags |= FLAG_SUPPRESS_NOTIFICATIONS
        if extra.get("discord_suppress_embeds"):
            flags |= FLAG_SUPPRESS_EMBEDS
        if flags:
            payload["flags"] = flags

        try:
            message = self._execute(ref, payload, files, content)
        except APIError as exc:
            if self._error_code(exc) != CODE_FORUM_NEEDS_THREAD:
                raise self._publish_error(exc) from exc
            # A forum channel takes posts, not loose messages: each one opens a
            # thread and the thread needs a title. Discord says so only when
            # asked, and sending a title to an ordinary channel is refused, so
            # the title goes on the second try.
            payload["thread_name"] = self._thread_name(content, text)
            try:
                message = self._execute(ref, payload, files, content)
            except APIError as retry_exc:
                raise self._publish_error(retry_exc) from retry_exc

        message_id = str(message.get("id") or "")
        if not message_id:
            raise PublishError(
                "Discord accepted the message but returned no message id.",
                platform=self.platform_name,
                raw_response=message if isinstance(message, dict) else {},
            )
        # In a forum this is the new thread's id, which is where the message lives.
        channel_id = str(message.get("channel_id") or ref.channel_id)
        url = f"{CHANNEL_URL}/{ref.guild_id}/{channel_id}/{message_id}" if ref.guild_id and channel_id else None
        return PublishResult(
            platform_post_id=message_id,
            url=url,
            extra={"discord_message_url": url or "", "discord_channel_id": channel_id},
        )

    def _execute(self, ref: WebhookRef, payload: dict, files: list[str], content: PublishContent) -> dict:
        """POST the message. ``wait=true`` makes Discord answer with the message."""
        params = {"wait": "true"}
        try:
            if not files:
                resp = self._request("POST", ref.url, params=params, json=payload)
            else:
                with contextlib.ExitStack() as stack:
                    uploads = {}
                    for index, path in enumerate(files):
                        handle = stack.enter_context(open(path, "rb"))  # noqa: SIM115
                        filename = self._attachment_name(path, index, content)
                        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                        uploads[f"files[{index}]"] = (filename, handle, mime)
                    resp = self._request(
                        "POST",
                        ref.url,
                        params=params,
                        data={"payload_json": json.dumps(payload)},
                        files=uploads,
                        timeout=UPLOAD_TIMEOUT,
                    )
        except httpx.ReadTimeout as exc:
            # The request went out whole and no answer came back, so the message
            # may well be in the channel. Discord's webhooks take no idempotency
            # key, and a second copy of an announcement is worse than a post
            # that has to be checked by hand.
            raise PublishError(
                "Discord did not confirm the message in time, so it may or may not have been posted. "
                "Check the channel before publishing it again.",
                platform=self.platform_name,
                retryable=False,
            ) from exc
        data = resp.json()
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _attachment_name(path: str, index: int, content: PublishContent) -> str:
        """A tidy filename for attachment ``index``.

        The local path is a temp file with a random name, and Discord shows the
        filename to whoever downloads the attachment. The extension is kept:
        Discord picks its inline player from it.
        """
        ext = os.path.splitext(path)[1].lower()
        kind = content.media_types[index] if index < len(content.media_types) else ""
        stem = {"video": "video", "image": "image", "gif": "image"}.get(kind, "attachment")
        return f"{stem}-{index + 1}{ext}"

    @staticmethod
    def _thread_name(content: PublishContent, text: str) -> str:
        """Title for a forum post: the post's title, else its first line."""
        title = (content.title or "").strip()
        if not title:
            title = next((line.strip() for line in text.splitlines() if line.strip()), "")
        return (title or "New post")[:MAX_THREAD_NAME_LENGTH]

    def _publish_error(self, exc: APIError) -> ProviderError:
        """Turn a refused publish into a sentence the composer can show."""
        code = self._error_code(exc)
        if isinstance(exc, RateLimitError):
            return exc
        if self._webhook_is_gone(exc):
            return PublishError(
                WEBHOOK_GONE_MESSAGE, platform=self.platform_name, raw_response=exc.raw_response, retryable=False
            )
        if exc.status_code == 413 or code == CODE_REQUEST_TOO_LARGE:
            return PublishError(
                "Discord refused the upload because a file is too large for this server. "
                f"The limit is {DEFAULT_ATTACHMENT_LIMIT_MB} MB per file unless the server is boosted. "
                "Use a smaller file for Discord.",
                platform=self.platform_name,
                raw_response=exc.raw_response,
                retryable=False,
            )
        if code == CODE_FORUM_NEEDS_TAG:
            return PublishError(
                "This Discord forum channel requires a tag on every post, which a webhook cannot add. "
                "Turn off “Require people to select tags” in the channel's settings, or connect a different channel.",
                platform=self.platform_name,
                raw_response=exc.raw_response,
                retryable=False,
            )
        if exc.status_code is not None and 400 <= exc.status_code < 500:
            # Sending the same message again earns the same answer.
            exc.retryable = False
        return exc

    # ------------------------------------------------------------------
    # Errors
    # ------------------------------------------------------------------

    @staticmethod
    def _error_code(exc: APIError) -> int | None:
        raw = exc.raw_response
        code = raw.get("code") if isinstance(raw, dict) else None
        return code if isinstance(code, int) else None

    def _webhook_is_gone(self, exc: APIError) -> bool:
        """Whether Discord says the webhook, or its token, no longer exists."""
        if self._error_code(exc) in (CODE_UNKNOWN_WEBHOOK, CODE_INVALID_WEBHOOK_TOKEN):
            return True
        return exc.status_code in (401, 404)

    def _error_for_response(self, response: httpx.Response) -> ProviderError:
        """Read Discord's rate-limit wait, which the base class cannot.

        Discord sends the wait as a decimal number of seconds in the body
        (``retry_after``) as well as in the header, and the base parser calls
        ``int()`` on the header alone.
        """
        if response.status_code != 429:
            return super()._error_for_response(response)
        body = self._safe_json(response)
        wait: float | None = None
        for candidate in (
            body.get("retry_after") if isinstance(body, dict) else None,
            response.headers.get("Retry-After"),
        ):
            try:
                wait = float(candidate)  # type: ignore[arg-type]
                break
            except (TypeError, ValueError):
                continue
        logger.error("Discord API request was rate limited (HTTP 429)")
        return RateLimitError(
            "Rate limit exceeded for Discord",
            retry_after=max(1, math.ceil(wait)) if wait is not None else None,
            platform=self.platform_name,
            raw_response=body if isinstance(body, dict) else {},
        )


def _image_data_uri(image: bytes) -> str:
    """Discord's "image data" format: a base64 data URI with the right type."""
    if image.startswith(b"\x89PNG"):
        mime = "image/png"
    elif image.startswith(b"GIF8"):
        mime = "image/gif"
    elif image[:4] == b"RIFF" and image[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        mime = "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(image).decode('ascii')}"
