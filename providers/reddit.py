"""Reddit provider, publishing through Composio.

Reddit has stopped accepting new requests for Data API access, so a
self-hosted Brightbean cannot register its own Reddit app. Composio
(https://composio.dev) runs an approved Reddit OAuth app and brokers it: a
person authorises their Reddit account with Composio once, and Brightbean then
calls Reddit's API *through* Composio with a project API key. Composio keeps
the Reddit tokens; Brightbean never sees them.

Two Composio endpoints are used (REST API v3.1):

``POST /tools/execute/proxy``
    Sends a raw request to ``oauth.reddit.com`` as the connected account.
    Parameters must travel in the query string: the proxy only takes a JSON
    body, and Reddit's form endpoints (``/api/submit``, ``/api/comment``)
    ignore JSON. The whole URL has to stay under roughly 8 KB.

``POST /tools/execute/<TOOL>``
    Composio's ready-made Reddit tools. Used only for bodies too long for a
    query string (a 40,000-character post, a 10,000-character comment).

Credentials
    App level (``PLATFORM_REDDIT_COMPOSIO_API_KEY`` and, optionally,
    ``PLATFORM_REDDIT_COMPOSIO_AUTH_CONFIG_ID``):
    ``credentials["composio_api_key"]`` and
    ``credentials["composio_auth_config_id"]``.

    Per account, filled in by the publish engine: ``credentials["subreddit"]``
    (the account is one subreddit) and ``credentials["composio_user_id"]`` (the
    Composio user the connection belongs to).

    The ``access_token`` every method takes is a connection handle,
    ``<connected account id>:<reddit username>`` (see ``connection_token``).
    It is not a secret on its own: it is useless without the project API key.
    The username rides along so that telling our own posts and comments apart
    from everyone else's does not cost an extra request each time.

Posts appear under the Reddit account that was authorised (``u/<name>``).
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx

from .base import SocialProvider
from .exceptions import APIError, ProviderError, PublishError, RateLimitError
from .types import (
    AccountProfile,
    AuthType,
    CommentResult,
    InboxMessage,
    MediaType,
    OAuthTokens,
    PostType,
    PublishContent,
    PublishResult,
    RateLimitConfig,
    ReplyResult,
)

logger = logging.getLogger(__name__)

COMPOSIO_API = "https://backend.composio.dev/api/v3.1"
TOOLKIT = "reddit"

# What a connection needs for everything this provider does. Reddit lets any
# app ask for any scope; Composio's managed app defaults to a narrower set, so
# the connect flow creates an auth config with these when none is configured.
REDDIT_SCOPES = (
    "identity",  # who is connected
    "read",  # posts and comments
    "submit",  # post and comment
    "edit",  # edit and delete our own posts
    "flair",  # set post flair
    "mysubreddits",  # list the subreddits the account moderates
    "modposts",  # NSFW / spoiler / pin, approve and remove
    "privatemessages",  # inbox replies and mentions
)

# Reddit's own limits for a submission.
MAX_TITLE_LENGTH = 300
MAX_BODY_LENGTH = 40000
MAX_COMMENT_LENGTH = 10000
MAX_GALLERY_ITEMS = 20

# The proxy carries Reddit's form fields in the query string, and the URL is
# refused past roughly 8 KB ("414 URI Too Long"). Anything whose encoded
# parameters exceed this goes through a Composio tool instead.
MAX_PROXY_QUERY_BYTES = 6000

# How long a "submission started" marker is kept, how much our clock and
# Reddit's may disagree, and how long a new post can take to show in listings.
_SUBMIT_MARKER_TTL = 3600
_CLOCK_SKEW = 30
_LISTING_LAG = 20

# How often, and how far apart, a request Reddit's edge blocked is tried again.
_BLOCKED_ATTEMPTS = 5
_BLOCKED_RETRY_DELAY = 1.5

# How far behind the newest comment already imported a poll still reads. A
# comment does not always show up in the order it was written: listings lag,
# and one held for moderation appears on approval carrying its original time.
# Cutting off at exactly the newest known comment would skip those for good;
# the inbox ignores what it already has, so reading the overlap again is free.
_INBOX_OVERLAP = timedelta(days=2)

# One page of a listing is the most Reddit returns per request.
_LISTING_LIMIT = 100
# Accounts whose comments nobody answers.
_IGNORED_AUTHORS = frozenset({"[deleted]", "automoderator"})

_SUBREDDIT_NAME = re.compile(r"^(?:u_)?[A-Za-z0-9_]{2,21}$")
_REDDIT_USERNAME = re.compile(r"^[A-Za-z0-9_-]{3,20}$")
_POST_ID_IN_PERMALINK = re.compile(r"/comments/([a-z0-9]+)(?:/|$)")
_RATELIMITED = re.compile(r"rate.?limit", re.IGNORECASE)
_RATELIMIT_WAIT = re.compile(r"(\d+)\s+(second|minute|hour)", re.IGNORECASE)


def clean_subreddit_name(raw: str | None) -> str | None:
    """Return a bare subreddit name (no ``r/``), or None if it isn't one."""
    name = (raw or "").strip()
    for prefix in ("/r/", "r/"):
        if name.lower().startswith(prefix):
            name = name[len(prefix) :]
            break
    name = name.strip("/")
    return name if _SUBREDDIT_NAME.match(name) else None


def composio_user_id(workspace_id) -> str:
    """The Composio user a workspace's Reddit connections are filed under."""
    return f"brightbean-{workspace_id}"


def connection_token(connected_account_id: str, username: str) -> str:
    """The handle stored as an account's access token."""
    return f"{connected_account_id}:{username}"


def split_connection_token(token: str | None) -> tuple[str, str]:
    """``(connected account id, reddit username)``; the username may be empty."""
    connected_account_id, _, username = (token or "").strip().partition(":")
    return connected_account_id, username if _REDDIT_USERNAME.match(username) else ""


class RedditProvider(SocialProvider):
    """Reddit through Composio's managed OAuth app."""

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    @property
    def platform_name(self) -> str:
        return "Reddit"

    @property
    def auth_type(self) -> AuthType:
        # OAuth, but brokered: the consent screen is Composio's Connect Link
        # and there is no code for us to exchange. OAUTH2 (not SESSION) so the
        # platform only shows as connectable once a Composio key is configured.
        return AuthType.OAUTH2

    @property
    def max_caption_length(self) -> int:
        return MAX_BODY_LENGTH

    @property
    def supported_post_types(self) -> list[PostType]:
        return [PostType.TEXT, PostType.LINK, PostType.IMAGE, PostType.CAROUSEL]

    @property
    def supported_media_types(self) -> list[MediaType]:
        # Video posts need Reddit's separate video upload and a poster frame;
        # not wired up.
        return [MediaType.JPEG, MediaType.PNG, MediaType.GIF]

    @property
    def required_scopes(self) -> list[str]:
        return list(REDDIT_SCOPES)

    @property
    def rate_limits(self) -> RateLimitConfig:
        # Reddit allows 100 requests a minute per OAuth client. Composio's app
        # is shared with its other customers, so stay far below that.
        return RateLimitConfig(requests_per_hour=600, requests_per_day=5000, publish_per_day=50)

    # ------------------------------------------------------------------
    # OAuth stubs (the connect flow is start_connection, not a code exchange)
    # ------------------------------------------------------------------

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        raise NotImplementedError("Reddit connects through a Composio Connect Link. Use connect_reddit.")

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        raise NotImplementedError("Reddit connects through a Composio Connect Link. Use connect_reddit.")

    # ------------------------------------------------------------------
    # Connecting
    # ------------------------------------------------------------------

    def start_connection(self, user_id: str, callback_url: str) -> tuple[str, str]:
        """Create a Connect Link. Returns ``(redirect_url, connected_account_id)``.

        The connected account stays ``INITIALIZING`` until the person approves
        on Reddit, so the id is safe to remember before they do.
        """
        link = self._composio(
            "POST",
            "/connected_accounts/link",
            {"auth_config_id": self._auth_config_id(), "user_id": user_id, "callback_url": callback_url},
        )
        redirect_url = str(link.get("redirect_url") or "")
        connected_account_id = str(link.get("connected_account_id") or "")
        if not redirect_url.startswith("https://") or not connected_account_id:
            raise APIError("Composio did not return a connect link", platform=self.platform_name, raw_response=link)
        return redirect_url, connected_account_id

    def connection_status(self, connected_account_id: str) -> str:
        """``ACTIVE`` once the person has approved; otherwise Composio's status."""
        data = self._composio("GET", f"/connected_accounts/{quote(connected_account_id, safe='')}")
        return str(data.get("status") or "").upper()

    def reddit_username(self, connected_account_id: str) -> str:
        """The Reddit account behind a connection (``acme_store``, no ``u/``)."""
        return self._username(connected_account_id)

    def moderated_subreddits(self, access_token: str) -> list[dict]:
        """The subreddits the connected Reddit account moderates."""
        pages: list[dict] = []
        after: str | None = None
        for _ in range(5):
            query = {"limit": str(_LISTING_LIMIT), "raw_json": "1"}
            if after:
                query["after"] = after
            listing = self._reddit(access_token, "GET", "/subreddits/mine/moderator", query)
            data = listing.get("data") if isinstance(listing, dict) else None
            if not isinstance(data, dict):
                break
            for sub in _listing_children(listing, "t5"):
                name = clean_subreddit_name(sub.get("display_name"))
                # A profile ("u_name") is listed as a moderated subreddit too.
                if not name or name.startswith("u_") or not sub.get("name"):
                    continue
                pages.append(
                    {
                        "id": str(sub["name"]),
                        "name": sub.get("title") or f"r/{name}",
                        "handle": f"r/{name}",
                        "subreddit": name,
                        "picture": _icon_url(sub),
                        "followers_count": _as_int(sub.get("subscribers")),
                    }
                )
            after = data.get("after")
            if not after:
                break
        return pages

    def _auth_config_id(self) -> str:
        """The Composio auth config connections are made with.

        Uses the configured one, else an existing config named ``brightbean-reddit``,
        else creates it on Composio's managed Reddit app with ``REDDIT_SCOPES``.
        """
        configured = str(self.credentials.get("composio_auth_config_id") or "").strip()
        if configured:
            return configured
        listing = self._composio("GET", "/auth_configs", params={"toolkit_slug": TOOLKIT, "limit": "50"})
        for item in listing.get("items") or []:
            toolkit = (item.get("toolkit") or {}).get("slug")
            if toolkit == TOOLKIT and item.get("name") == "brightbean-reddit" and item.get("status") != "DISABLED":
                return str(item["id"])
        created = self._composio(
            "POST",
            "/auth_configs",
            {
                "toolkit": {"slug": TOOLKIT},
                "auth_config": {
                    "type": "use_composio_managed_auth",
                    "name": "brightbean-reddit",
                    "credentials": {"scopes": ",".join(REDDIT_SCOPES)},
                },
            },
        )
        auth_config_id = str((created.get("auth_config") or {}).get("id") or "")
        if not auth_config_id:
            raise APIError("Composio did not create an auth config", platform=self.platform_name, raw_response=created)
        return auth_config_id

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------

    def get_profile(self, access_token: str) -> AccountProfile:
        """The subreddit this account posts to."""
        subreddit = self._subreddit()
        about = self._reddit(access_token, "GET", f"/r/{subreddit}/about", {"raw_json": "1"})
        sub = about.get("data") if isinstance(about, dict) else None
        if not isinstance(sub, dict) or not sub.get("name"):
            raise APIError(
                f"Reddit did not describe r/{subreddit}",
                platform=self.platform_name,
                raw_response=about if isinstance(about, dict) else {},
            )
        name = clean_subreddit_name(sub.get("display_name")) or subreddit
        return AccountProfile(
            platform_id=str(sub["name"]),
            name=sub.get("title") or f"r/{name}",
            handle=f"r/{name}",
            avatar_url=_icon_url(sub),
            follower_count=_as_int(sub.get("subscribers")),
            extra={
                "subreddit": name,
                "is_moderator": bool(sub.get("user_is_moderator")),
                "is_banned": bool(sub.get("user_is_banned")),
                "subreddit_type": str(sub.get("subreddit_type") or ""),
                "submission_type": str(sub.get("submission_type") or ""),
            },
        )

    def revoke_token(self, access_token: str) -> bool:
        """Delete the connection at Composio, which discards its Reddit tokens.

        One connection can serve several subreddits, so the caller must only
        do this for the last account using it.
        """
        connected_account_id = split_connection_token(access_token)[0]
        if not connected_account_id or not str(self.credentials.get("composio_api_key") or "").strip():
            # Nothing to delete, or no key to delete it with.
            return False
        self._composio("DELETE", f"/connected_accounts/{quote(connected_account_id, safe='')}")
        return True

    def validate_token(self, access_token: str) -> bool:
        try:
            return self.connection_status(self._connected_account(access_token)) == "ACTIVE"
        except ProviderError:
            return False

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        subreddit = self._subreddit()
        title = (content.title or "").strip()
        if not title:
            raise self._refused("Reddit requires a post title. Set the title before publishing.")
        if len(title) > MAX_TITLE_LENGTH:
            raise self._refused(
                f"Reddit titles are limited to {MAX_TITLE_LENGTH} characters (this one has {len(title)})."
            )

        media = list(content.media_files or [])
        if any(content.is_video(i) for i in range(max(len(media), len(content.media_urls)))):
            raise self._refused("Reddit video posts aren't supported yet. Remove the video or post an image instead.")
        if content.media_urls and not media:
            raise PublishError("The images for this Reddit post were not downloaded", platform=self.platform_name)
        if len(media) > MAX_GALLERY_ITEMS:
            raise self._refused(f"A Reddit gallery holds at most {MAX_GALLERY_ITEMS} images.")

        text = (content.text or "").strip()
        if len(text) > MAX_BODY_LENGTH:
            raise self._refused(f"Reddit post bodies are limited to {MAX_BODY_LENGTH} characters.")

        extra = content.extra if isinstance(content.extra, dict) else {}
        options = {
            "flair_id": _clean_str(extra.get("reddit_flair_id")),
            "flair_text": _clean_str(extra.get("reddit_flair_text")),
            "nsfw": bool(extra.get("reddit_nsfw")),
            "spoiler": bool(extra.get("reddit_spoiler")),
        }
        link_url = (content.link_url or "").strip()
        if link_url and not media and not link_url.lower().startswith(("http://", "https://")):
            raise self._refused("The Reddit link must start with http:// or https://.")

        # Reddit has no idempotency key. The engine retries a publish whose
        # outcome is unknown (timeout, 5xx), so remember that a submission was
        # started and, on a later attempt, look for the post before sending it
        # again.
        started_at = time.time()
        marker_key = f"reddit:submit:{content.idempotency_key}"
        cache = content.upload_cache if content.idempotency_key else None
        result: PublishResult | None = None
        if cache is not None:
            earlier = _as_float(cache.get(marker_key), 0.0)
            found = (
                self._find_earlier_post(access_token, subreddit, title, earlier, content.should_stop)
                if earlier
                else None
            )
            if found:
                logger.info("Reddit post for %s already exists as %s", content.idempotency_key, found["name"])
                result = self._result(
                    found["name"],
                    found.get("permalink"),
                    {"reconciled": True, "stickied": bool(found.get("stickied"))},
                )
            else:
                cache.set(marker_key, str(started_at), _SUBMIT_MARKER_TTL)

        try:
            if result is not None:
                pass
            elif media:
                # Images win over a link: the user attached them to this post,
                # and a link post can carry neither images nor body text.
                assets = [self._upload_image(access_token, path) for path in media]
                if len(assets) == 1:
                    result = self._submit_image(access_token, subreddit, title, text, assets[0], options, started_at)
                else:
                    result = self._submit_gallery(access_token, subreddit, title, text, assets, options)
            elif link_url:
                # A Reddit link post has no body. The composer says so next to
                # the link field; the caption is deliberately not sent.
                result = self._submit(access_token, subreddit, title, "link", options, url=link_url)
            else:
                result = self._submit(access_token, subreddit, title, "self", options, text=text)
        except ProviderError as exc:
            if cache is not None and _is_clean_refusal(exc):
                # Reddit said no, so there is nothing to look for next time.
                cache.set(marker_key, "", _SUBMIT_MARKER_TTL)
            raise

        # A post adopted from an earlier attempt may already have been pinned by it.
        if extra.get("reddit_sticky") and not result.extra.get("stickied"):
            self._best_effort(
                "pin the post",
                result,
                access_token,
                "/api/set_subreddit_sticky",
                {"api_type": "json", "id": result.platform_post_id, "state": "true"},
            )
        return result

    def publish_comment(self, access_token: str, post_id: str, text: str) -> CommentResult:
        comment_id, data = self._comment(access_token, post_id, text)
        return CommentResult(platform_comment_id=comment_id, extra=data)

    def reply_to_comment(self, access_token: str, comment_id: str, text: str, extra: dict | None = None) -> ReplyResult:
        reply_id, data = self._comment(access_token, comment_id, text)
        return ReplyResult(platform_message_id=reply_id, extra=data)

    def find_own_comment(self, access_token: str, post_id: str, text: str) -> str | None:
        """Id of a top-level comment we already made on ``post_id`` with ``text``."""
        wanted = (text or "").strip()
        article = post_id[3:] if post_id.startswith("t3_") else post_id
        listing = self._reddit(
            access_token,
            "GET",
            f"/comments/{quote(article, safe='')}",
            {"raw_json": "1", "limit": "100", "depth": "1", "sort": "new"},
        )
        if not isinstance(listing, list) or len(listing) < 2:
            return None
        me = self._username(access_token).lower()
        for comment in _listing_children(listing[1], "t1"):
            if str(comment.get("author") or "").lower() == me and (comment.get("body") or "").strip() == wanted:
                return str(comment.get("name") or "") or None
        return None

    # ------------------------------------------------------------------
    # Inbox
    # ------------------------------------------------------------------

    def get_messages(self, access_token: str, since: datetime | None = None) -> list[InboxMessage]:
        """Comments that want an answer from this account, newest first.

        In a subreddit the account moderates that is every new comment: the
        community is the account's to look after. Anywhere else it is only the
        replies to the account's own posts and comments, read from the Reddit
        inbox — a busy subreddit's comment stream would bury them, and the rest
        of it is none of this account's business.

        Direct messages and modmail are not read.
        """
        subreddit = self._subreddit()
        me = self._username(access_token).lower()
        listing = self._reddit(
            access_token, "GET", f"/r/{subreddit}/comments", {"limit": str(_LISTING_LIMIT), "raw_json": "1"}
        )
        comments = _listing_children(listing, "t1")
        # Reddit only says "you can moderate this" on things in subreddits the
        # account moderates, which saves storing (and refreshing) that fact.
        if not any(comment.get("can_mod_post") for comment in comments):
            inbox = self._reddit(
                access_token,
                "GET",
                "/message/inbox",
                {"limit": str(_LISTING_LIMIT), "raw_json": "1", "mark": "false"},
            )
            comments = [
                item
                for item in _listing_children(inbox, "t1")
                if item.get("was_comment") and str(item.get("subreddit") or "").lower() == subreddit.lower()
            ]

        messages: list[InboxMessage] = []
        for comment in comments:
            author = str(comment.get("author") or "")
            if not comment.get("name") or author.lower() == me or author.lower() in _IGNORED_AUTHORS:
                continue
            timestamp = datetime.fromtimestamp(_as_float(comment.get("created_utc"), 0.0), tz=UTC)
            if since is not None and timestamp < _aware(since) - _INBOX_OVERLAP:
                continue
            messages.append(self._inbox_message(comment, author, timestamp, subreddit))
        return messages

    def _inbox_message(self, comment: dict, author: str, timestamp: datetime, subreddit: str) -> InboxMessage:
        # A subreddit listing carries the comment's permalink and its post's
        # link id; an inbox item carries a "context" path instead of both.
        path = str(comment.get("permalink") or comment.get("context") or "")
        post_id = str(comment.get("link_id") or "")
        if not post_id:
            match = _POST_ID_IN_PERMALINK.search(path)
            post_id = f"t3_{match.group(1)}" if match else ""
        post_path = str(comment.get("link_permalink") or "")
        if not post_path and post_id:
            post_path = f"/r/{subreddit}/comments/{post_id[3:]}/"
        return InboxMessage(
            platform_message_id=str(comment["name"]),
            sender_id=str(comment.get("author_fullname") or author),
            sender_name=f"u/{author}",
            text=str(comment.get("body") or ""),
            timestamp=timestamp,
            message_type="comment",
            extra={
                "comment_id": str(comment["name"]),
                # Matches PlatformPost.platform_post_id, which links the
                # comment to the post it was made on.
                "post_id": post_id,
                "parent_id": str(comment.get("parent_id") or ""),
                "permalink_url": _reddit_url(path.split("?")[0]),
                "post_permalink_url": _reddit_url(post_path),
                "post_title": str(comment.get("link_title") or ""),
                "subreddit": subreddit,
                "sender_handle": f"u/{author}",
                "source": "poll",
            },
        )

    # ------------------------------------------------------------------
    # Submission helpers
    # ------------------------------------------------------------------

    def _submit(
        self,
        access_token: str,
        subreddit: str,
        title: str,
        kind: str,
        options: dict,
        *,
        text: str = "",
        url: str = "",
    ) -> PublishResult:
        query = {
            "api_type": "json",
            "sr": subreddit,
            "kind": kind,
            "title": title,
            "resubmit": "true",
            "raw_json": "1",
            **_submit_options(options),
        }
        if kind == "self":
            query["text"] = text
        else:
            query["url"] = url

        if _encoded_size(query) <= MAX_PROXY_QUERY_BYTES:
            data = self._submission_data(self._reddit(access_token, "POST", "/api/submit", query), "post")
            post_id = str(data.get("name") or "")
            if not post_id:
                raise PublishError(
                    "Reddit accepted the request but returned no post id",
                    platform=self.platform_name,
                    raw_response=data,
                )
            return self._result(post_id, data.get("url"), data)

        # Too long for a query string: Composio's tool sends it as a form body.
        # The tool knows the flair template but none of the other options, so
        # those are applied to the post afterwards.
        arguments = {"subreddit": subreddit, "title": title, "kind": kind}
        if kind == "self":
            arguments["text"] = text
        else:
            arguments["url"] = url
        if options.get("flair_id"):
            arguments["flair_id"] = options["flair_id"]
        data = self._tool(access_token, "REDDIT_CREATE_REDDIT_POST", arguments, "post")
        post_id = str(data.get("name") or "")
        if not post_id and data.get("id"):
            post_id = f"t3_{data['id']}"
        if not post_id:
            raise PublishError(
                "Reddit accepted the request but returned no post id",
                platform=self.platform_name,
                raw_response=data,
            )
        result = self._result(post_id, data.get("url"), data)
        if options.get("nsfw"):
            self._best_effort("mark the post NSFW", result, access_token, "/api/marknsfw", {"id": post_id})
        if options.get("spoiler"):
            self._best_effort("mark the post as a spoiler", result, access_token, "/api/spoiler", {"id": post_id})
        if options.get("flair_id") and options.get("flair_text"):
            self._best_effort(
                "set the flair text",
                result,
                access_token,
                f"/r/{subreddit}/api/selectflair",
                {
                    "api_type": "json",
                    "link": post_id,
                    "flair_template_id": options["flair_id"],
                    "text": options["flair_text"],
                },
            )
        return result

    def _submit_image(
        self,
        access_token: str,
        subreddit: str,
        title: str,
        text: str,
        asset: dict,
        options: dict,
        started_at: float,
    ) -> PublishResult:
        query = {
            "api_type": "json",
            "sr": subreddit,
            "kind": "image",
            "title": title,
            "url": asset["url"],
            "resubmit": "true",
            "raw_json": "1",
            **_submit_options(options),
        }
        if text:
            query["text"] = text
        if _encoded_size(query) > MAX_PROXY_QUERY_BYTES:
            # No other route: Composio's post tool has no image kind, and the
            # gallery endpoint (which takes a body of any length) needs two.
            raise self._refused(
                "The body is too long for a single-image Reddit post through this connection "
                "(about 5,000 characters). Shorten it, or attach a second image to post a gallery."
            )
        self._submission_data(self._reddit(access_token, "POST", "/api/submit", query), "post")
        # Reddit creates an image post asynchronously and answers with a
        # websocket URL instead of an id, so read the new post back.
        found: dict = {}

        def _appeared() -> bool:
            post = self._find_own_post(access_token, subreddit, title, since=started_at)
            if post:
                found.update(post)
            return bool(post)

        self._poll_until(
            _appeared,
            deadline=time.monotonic() + 45,
            interval=3,
            on_timeout=lambda: PublishError(
                # Left retryable, and deliberately not a "clean refusal": the
                # submission marker stays, so the next attempt looks for this
                # post before it sends anything.
                "Reddit accepted the image post but it has not appeared yet",
                platform=self.platform_name,
            ),
        )
        return self._result(found["name"], found.get("permalink"), {"asset_id": asset["asset_id"]})

    def _submit_gallery(
        self,
        access_token: str,
        subreddit: str,
        title: str,
        text: str,
        assets: list[dict],
        options: dict,
    ) -> PublishResult:
        body: dict = {
            "api_type": "json",
            "sr": subreddit,
            "title": title,
            "items": [{"media_id": asset["asset_id"], "caption": "", "outbound_url": ""} for asset in assets],
            "sendreplies": True,
            "resubmit": True,
            "nsfw": bool(options.get("nsfw")),
            "spoiler": bool(options.get("spoiler")),
            "show_error_list": True,
        }
        if text:
            body["text"] = text
        if options.get("flair_id"):
            body["flair_id"] = options["flair_id"]
        if options.get("flair_text"):
            body["flair_text"] = options["flair_text"]
        data = self._submission_data(
            self._reddit(access_token, "POST", "/api/submit_gallery_post.json", body=body), "post"
        )
        post_id = str(data.get("id") or data.get("name") or "")
        if post_id and not post_id.startswith("t3_"):
            post_id = f"t3_{post_id}"
        if not post_id:
            raise PublishError(
                "Reddit accepted the gallery but returned no post id",
                platform=self.platform_name,
                raw_response=data,
            )
        return self._result(post_id, data.get("url"), data)

    def _upload_image(self, access_token: str, path: str) -> dict:
        """Hand one image file to Reddit's media store. Returns its asset."""
        filename = os.path.basename(path) or "image"
        mime = mimetypes.guess_type(filename)[0] or "image/jpeg"
        if mime not in ("image/jpeg", "image/png", "image/gif"):
            raise self._refused("Reddit accepts JPEG, PNG and GIF images.")
        # Asking for an upload slot changes nothing, so it is safe to repeat.
        lease = self._reddit(
            access_token,
            "POST",
            "/api/media/asset.json",
            {"filepath": filename, "mimetype": mime},
            retry_blocked=True,
        )
        args = lease.get("args") if isinstance(lease, dict) else None
        asset = lease.get("asset") if isinstance(lease, dict) else None
        if not isinstance(args, dict) or not isinstance(asset, dict) or not asset.get("asset_id"):
            raise PublishError(
                "Reddit did not open an image upload",
                platform=self.platform_name,
                raw_response=lease if isinstance(lease, dict) else {},
            )
        action = str(args.get("action") or "")
        upload_url = f"https:{action}" if action.startswith("//") else action
        fields = {f["name"]: f["value"] for f in args.get("fields") or [] if "name" in f}
        if not upload_url.startswith("https://") or "key" not in fields:
            raise PublishError("Reddit returned an unusable image upload", platform=self.platform_name)
        # The lease is a presigned form post to Reddit's S3 bucket. It carries
        # its own signature, so it goes straight there with no credentials.
        try:
            with open(path, "rb") as handle, httpx.Client(timeout=120) as client:
                response = client.post(upload_url, data=fields, files={"file": (filename, handle, mime)})
        except (OSError, httpx.HTTPError) as exc:
            raise PublishError(f"Uploading the image to Reddit failed: {exc}", platform=self.platform_name) from exc
        if response.status_code >= 400:
            raise PublishError(
                f"Reddit's media store refused the image (HTTP {response.status_code})",
                platform=self.platform_name,
            )
        return {"asset_id": str(asset["asset_id"]), "url": f"{upload_url}/{fields['key']}"}

    def _comment(self, access_token: str, thing_id: str, text: str) -> tuple[str, dict]:
        text = (text or "").strip()
        if not text:
            raise self._refused("A Reddit comment cannot be empty.")
        if len(text) > MAX_COMMENT_LENGTH:
            raise self._refused(f"Reddit comments are limited to {MAX_COMMENT_LENGTH} characters.")
        query = {"api_type": "json", "thing_id": thing_id, "text": text, "raw_json": "1"}
        if _encoded_size(query) <= MAX_PROXY_QUERY_BYTES:
            data = self._submission_data(self._reddit(access_token, "POST", "/api/comment", query), "comment")
            things = data.get("things") or []
            comment = (things[0].get("data") if things else None) or {}
            comment_id = str(comment.get("name") or "")
        else:
            comment = self._tool(
                access_token, "REDDIT_POST_REDDIT_COMMENT", {"thing_id": thing_id, "text": text}, "comment"
            )
            things = ((comment.get("json") or {}).get("data") or {}).get("things") or []
            if things:
                comment = things[0].get("data") or {}
            comment_id = str(comment.get("name") or "")
            if not comment_id and comment.get("id"):
                comment_id = f"t1_{comment['id']}"
        if not comment_id:
            raise PublishError(
                "Reddit accepted the comment but returned no comment id",
                platform=self.platform_name,
                raw_response=comment if isinstance(comment, dict) else {},
            )
        return comment_id, {"id": comment_id, "permalink": comment.get("permalink")}

    def _find_earlier_post(self, access_token: str, subreddit: str, title: str, started_at: float, should_stop):
        """The post an earlier attempt at this publish made, if it made one.

        A new post takes a few seconds to show up in listings, so an attempt
        that follows closely on the last one keeps looking for that long
        before concluding nothing was posted.
        """
        while True:
            found = self._find_own_post(access_token, subreddit, title, since=started_at)
            if found or time.time() - started_at >= _LISTING_LAG or (should_stop is not None and should_stop()):
                return found
            time.sleep(3)

    def _find_own_post(self, access_token: str, subreddit: str, title: str, *, since: float) -> dict | None:
        """The newest post in ``subreddit`` by the connected account titled ``title``."""
        listing = self._reddit(access_token, "GET", f"/r/{subreddit}/new", {"limit": "25", "raw_json": "1"})
        me = self._username(access_token).lower()
        for post in _listing_children(listing, "t3"):
            if (
                str(post.get("author") or "").lower() == me
                and (post.get("title") or "").strip() == title
                and _as_float(post.get("created_utc"), 0.0) >= since - _CLOCK_SKEW
                and post.get("name")
            ):
                return post
        return None

    def _best_effort(self, what: str, result: PublishResult, access_token: str, endpoint: str, query: dict) -> None:
        """Apply an option to a post that is already live.

        The post exists by now, so a refusal here (most often: the account is
        not a moderator, or the connection predates the ``modposts`` scope)
        must not fail the publish and send the engine round to post again.
        """
        try:
            self._reddit(access_token, "POST", endpoint, query)
        except ProviderError as exc:
            logger.warning("Reddit: could not %s on %s: %s", what, result.platform_post_id, exc)
            result.extra.setdefault("warnings", []).append(f"Could not {what}.")

    def _submission_data(self, response, what: str) -> dict:
        """Unwrap Reddit's ``{"json": {"errors": [...], "data": {...}}}`` envelope."""
        envelope = response.get("json") if isinstance(response, dict) else None
        if not isinstance(envelope, dict):
            raise PublishError(
                f"Reddit returned an unreadable answer to the {what}",
                platform=self.platform_name,
                raw_response=response if isinstance(response, dict) else {},
            )
        errors = envelope.get("errors") or []
        if errors:
            raise self._reddit_refusal(errors, what, response, envelope.get("ratelimit"))
        data = envelope.get("data")
        return data if isinstance(data, dict) else {}

    def _reddit_refusal(self, errors: list, what: str, raw: dict, wait=None) -> ProviderError:
        """Reddit answers 200 with an error list when it refuses a submission."""
        first = errors[0] if errors else []
        code = str(first[0]) if isinstance(first, (list, tuple)) and first else ""
        reason = str(first[1]) if isinstance(first, (list, tuple)) and len(first) > 1 else str(first)
        if code == "RATELIMIT":
            return RateLimitError(
                f"Reddit is rate limiting this account: {reason[:200]}",
                # Reddit states the wait in seconds beside the message.
                retry_after=int(_as_float(wait, 0.0)) + 5 if _as_float(wait, 0.0) > 0 else _retry_after_seconds(reason),
                platform=self.platform_name,
                raw_response=raw,
            )
        # Everything else is Reddit refusing this exact request (flair required,
        # banned domain, not allowed to post here). Sending it again unchanged
        # gets the same answer, and the reason is the useful thing to show.
        return PublishError(
            f"Reddit refused the {what}: {reason[:200]}",
            platform=self.platform_name,
            raw_response=raw,
            retryable=False,
        )

    def _result(self, post_id: str, url: str | None, extra: dict) -> PublishResult:
        return PublishResult(platform_post_id=post_id, url=_reddit_url(url) or None, extra=dict(extra))

    def _refused(self, message: str) -> PublishError:
        return PublishError(message, platform=self.platform_name, retryable=False)

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _subreddit(self) -> str:
        subreddit = clean_subreddit_name(self.credentials.get("subreddit"))
        if not subreddit:
            raise APIError(
                "This Reddit account has no subreddit. Reconnect it.",
                status_code=401,
                platform=self.platform_name,
                retryable=False,
            )
        return subreddit

    def _username(self, access_token: str) -> str:
        connected_account_id, username = split_connection_token(access_token)
        if username:
            return username
        cached = getattr(self, "_cached_username", None)
        if cached and cached[0] == connected_account_id:
            return cached[1]
        me = self._reddit(access_token, "GET", "/api/v1/me", {"raw_json": "1"})
        name = str(me.get("name") or "") if isinstance(me, dict) else ""
        if not name:
            raise APIError("Reddit did not say which account is connected", platform=self.platform_name)
        self._cached_username = (connected_account_id, name)
        return name

    def _reddit(
        self,
        access_token: str,
        method: str,
        endpoint: str,
        query: dict | None = None,
        *,
        body: dict | None = None,
        retry_blocked: bool | None = None,
    ):
        """Call ``oauth.reddit.com`` through Composio. Returns Reddit's parsed body.

        Reddit's edge sometimes turns a request away with an HTML "blocked"
        page (HTTP 403) before it reaches the API, seemingly depending on the
        address the request left Composio from. Nothing has happened at that
        point, so a read is simply tried again; ``retry_blocked`` extends that
        to a write that is safe to repeat.
        """
        payload: dict = {
            "connected_account_id": self._connected_account(access_token),
            "endpoint": endpoint,
            "method": method,
        }
        user_id = str(self.credentials.get("composio_user_id") or "").strip()
        if user_id:
            payload["user_id"] = user_id
        if query:
            payload["parameters"] = [
                {"name": name, "value": str(value), "type": "query"}
                for name, value in query.items()
                if value is not None
            ]
        if body is not None:
            payload["body"] = body
        if retry_blocked is None:
            retry_blocked = method == "GET"
        attempts = _BLOCKED_ATTEMPTS if retry_blocked else 1
        for attempt in range(1, attempts + 1):
            answer = self._composio("POST", "/tools/execute/proxy", payload)
            status = answer.get("status")
            data = answer.get("data")
            if not (isinstance(status, int) and status >= 400):
                return data
            blocked = status == 403 and isinstance(data, str) and data.lstrip().startswith("<")
            if not blocked or attempt == attempts:
                raise self._reddit_http_error(status, data, answer.get("headers"), f"{method} {endpoint}")
            logger.info("Reddit's edge blocked %s %s (attempt %d); trying again", method, endpoint, attempt)
            time.sleep(_BLOCKED_RETRY_DELAY * attempt)
        raise AssertionError("unreachable")  # pragma: no cover

    def _tool(self, access_token: str, slug: str, arguments: dict, what: str) -> dict:
        """Run one of Composio's ready-made Reddit tools. Returns its data."""
        payload: dict = {"connected_account_id": self._connected_account(access_token), "arguments": arguments}
        user_id = str(self.credentials.get("composio_user_id") or "").strip()
        if user_id:
            payload["user_id"] = user_id
        answer = self._composio("POST", f"/tools/execute/{slug}", payload)
        data = answer.get("data")
        data = data if isinstance(data, dict) else {}
        if not answer.get("successful") or data.get("success") is False:
            reason = _clean_str(answer.get("error")) or _clean_str(data.get("error")) or _clean_str(data.get("message"))
            if reason and _RATELIMITED.search(reason):
                raise RateLimitError(
                    f"Reddit is rate limiting this account: {reason[:200]}",
                    retry_after=_retry_after_seconds(reason),
                    platform=self.platform_name,
                    raw_response=answer,
                )
            raise PublishError(
                f"Reddit refused the {what}: {(reason or 'no reason given')[:200]}",
                platform=self.platform_name,
                raw_response=answer,
                retryable=False,
            )
        return data

    def _composio(self, method: str, path: str, payload: dict | None = None, *, params: dict | None = None) -> dict:
        api_key = str(self.credentials.get("composio_api_key") or "").strip()
        if not api_key:
            raise APIError(
                "Reddit is not configured: no Composio API key is set.",
                status_code=401,
                platform=self.platform_name,
                retryable=False,
            )
        response = self._request(
            method,
            f"{COMPOSIO_API}{path}",
            headers={"x-api-key": api_key, "Accept": "application/json"},
            params=params,
            json=payload,
            timeout=90,
        )
        data = self._safe_json(response)
        return data if isinstance(data, dict) else {}

    def _connected_account(self, access_token: str) -> str:
        connected_account_id = split_connection_token(access_token)[0]
        if not connected_account_id:
            raise APIError(
                "This Reddit account is not connected. Reconnect it.",
                status_code=401,
                platform=self.platform_name,
                retryable=False,
            )
        return connected_account_id

    def _reddit_http_error(self, status: int, data, headers, call: str) -> ProviderError:
        """An HTTP error Reddit itself answered (relayed by the proxy)."""
        raw = dict(data) if isinstance(data, dict) else {"body": str(data)[:500]}
        raw["call"] = call
        logger.warning("Reddit answered HTTP %s to %s", status, call)
        if status == 429:
            retry_after = _as_int((headers or {}).get("retry-after")) if isinstance(headers, dict) else 0
            return RateLimitError(
                "Reddit is rate limiting this connection",
                retry_after=retry_after or None,
                platform=self.platform_name,
                raw_response=raw,
            )
        if status == 401:
            message = "Reddit no longer accepts this connection. Reconnect the account."
        elif status == 403:
            message = (
                "Reddit refused this action. The account may lack permission in this subreddit, "
                "or the connection is missing a permission: reconnect to grant it."
            )
        elif status == 404:
            message = "Reddit could not find that subreddit or post."
        else:
            message = f"Reddit API error {status}"
        return APIError(message, status_code=status, platform=self.platform_name, raw_response=raw)

    def _error_for_response(self, response: httpx.Response) -> ProviderError:
        # Errors from Composio itself (not relayed from Reddit). The base
        # contract holds: 429 stays a RateLimitError, the rest an APIError with
        # status_code.
        if response.status_code == 429:
            return super()._error_for_response(response)
        raw = self._safe_json(response)
        error = raw.get("error") if isinstance(raw, dict) else None
        detail = _clean_str(error.get("message")) if isinstance(error, dict) else None
        if response.status_code == 401:
            message = "Composio refused the API key configured for Reddit."
        elif response.status_code in (403, 404) and "connected" in (detail or "").lower():
            message = "The Reddit connection no longer exists at Composio. Reconnect the account."
        else:
            message = f"Composio error {response.status_code}" + (f": {detail[:300]}" if detail else "")
        return APIError(
            message,
            status_code=response.status_code,
            platform=self.platform_name,
            raw_response=raw if isinstance(raw, dict) else {},
            # A refused key or a missing connection does not heal by retrying.
            retryable=response.status_code not in (401, 403, 404),
        )


def _listing_children(listing, kind: str) -> list[dict]:
    """The ``data`` of every ``kind`` thing in a Reddit listing."""
    data = listing.get("data") if isinstance(listing, dict) else None
    children = data.get("children") if isinstance(data, dict) else None
    return [
        child["data"]
        for child in children or []
        if isinstance(child, dict) and child.get("kind") == kind and isinstance(child.get("data"), dict)
    ]


def _reddit_url(path: str | None) -> str:
    """An absolute reddit.com URL for a permalink path; other values pass through."""
    path = (path or "").strip()
    return f"https://www.reddit.com{path}" if path.startswith("/") else path


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _submit_options(options: dict) -> dict:
    query: dict = {}
    if options.get("flair_id"):
        query["flair_id"] = options["flair_id"]
    if options.get("flair_text"):
        query["flair_text"] = options["flair_text"]
    if options.get("nsfw"):
        query["nsfw"] = "true"
    if options.get("spoiler"):
        query["spoiler"] = "true"
    return query


def _encoded_size(query: dict) -> int:
    return sum(len(quote(str(name), safe="")) + len(quote(str(value), safe="")) + 2 for name, value in query.items())


def _retry_after_seconds(reason: str) -> int | None:
    """Read the wait out of a rate-limit message.

    Messages name more than one duration ("Take a break for 5 seconds ...
    wait approximately 7 minute(s) and 37 second(s)"); the longest is the one
    that is safe to act on.
    """
    waits = [
        int(amount) * {"second": 1, "minute": 60, "hour": 3600}[unit.lower()]
        for amount, unit in _RATELIMIT_WAIT.findall(reason or "")
    ]
    # Rounded up to the next minute: "7 minutes and 37 seconds" reads as 7m.
    return max(waits) + 60 if waits else None


def _is_clean_refusal(exc: ProviderError) -> bool:
    """Whether Reddit definitely did not create anything for this request."""
    if isinstance(exc, RateLimitError):
        return True
    status = getattr(exc, "status_code", None)
    if status is not None:
        return 400 <= status < 500
    return not exc.retryable


def _icon_url(subreddit: dict) -> str | None:
    for key in ("community_icon", "icon_img"):
        url = str(subreddit.get(key) or "").strip()
        if url.startswith("https://"):
            # With raw_json=1 the URL is already unescaped; keep the signed query.
            return url
    return None


def _clean_str(value) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _as_int(value) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
