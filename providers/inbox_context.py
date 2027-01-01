"""What an inbox item answers.

A comment, mention or direct message is only half a conversation: the inbox
needs the post it was left on, the comment it replies to, or the story, post or
message it answers. Each provider's ``get_inbox_context`` returns that as a list
of plain items, built by the helpers here so every platform speaks one shape:

    {"role": "post" | "parent" | "mention" | "story" | "share" | "quoted",
     "label": "On your post", "text": "...", "author": "...",
     "image": "https://...", "video": "https://...", "link": "https://..."}

Only https URLs are kept, text is trimmed, and nothing raw from the platform is
stored. Every fetch is best effort: a failure gives fewer items, never an error.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

TEXT_LIMIT = 1000
ROLES = ("post", "parent", "mention", "story", "share", "quoted")
CONTEXT_TIMEOUT = 10

INSTAGRAM_MEDIA_FIELDS = "caption,media_type,media_url,thumbnail_url,permalink,username,timestamp"
INSTAGRAM_SHORTCODE = re.compile(r"instagram\.com/(?:[\w.]+/)?(?:p|reel|reels|tv)/([\w-]+)")


def safe_url(value) -> str:
    try:
        parsed = urlsplit(str(value or ""))
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return str(value)


def item(role: str, label: str, *, text="", author="", image="", video="", link="") -> dict:
    text = str(text or "").strip()
    if len(text) > TEXT_LIMIT:
        text = text[: TEXT_LIMIT - 1].rstrip() + "…"
    return {
        "role": role if role in ROLES else "post",
        "label": str(label or "")[:120],
        "text": text,
        "author": str(author or "")[:120],
        "image": safe_url(image),
        "video": safe_url(video),
        "link": safe_url(link),
    }


def _get(request, url, *, access_token, params=None, headers=None) -> dict:
    kwargs = {"access_token": access_token, "params": params or {}, "timeout": CONTEXT_TIMEOUT}
    if headers:
        kwargs["headers"] = headers
    data = request("GET", url, **kwargs).json()
    return data if isinstance(data, dict) else {}


def _attempt(what: str, platform: str, fn):
    try:
        return fn()
    except Exception as exc:  # best effort: the inbox still shows the message
        logger.info("Inbox context: %s %s not fetched (%s)", platform, what, type(exc).__name__)
        return None


# --- Instagram (both logins) -------------------------------------------------


def instagram_media_item(media: dict, label: str, role: str = "post") -> dict:
    video = media.get("media_type") == "VIDEO"
    return item(
        role,
        label,
        text=media.get("caption", ""),
        author=media.get("username", ""),
        image=media.get("thumbnail_url") if video else media.get("media_url") or media.get("thumbnail_url"),
        link=media.get("permalink", ""),
    )


def instagram_context(request, *, base_url, ig_user_id, access_token, message_type, extra, platform) -> list[dict]:
    extra = extra or {}
    items: list[dict] = []
    if message_type == "dm":
        return instagram_dm_context(
            request, base_url=base_url, ig_user_id=ig_user_id, access_token=access_token, extra=extra, platform=platform
        )

    media_id = str(extra.get("media_id") or extra.get("post_id") or extra.get("stored_post_id") or "")
    if message_type == "mention" and ig_user_id:
        comment_id = str(extra.get("comment_id") or "")
        if comment_id:
            data = _attempt(
                "mentioned comment",
                platform,
                lambda: _get(
                    request,
                    f"{base_url}/{ig_user_id}",
                    access_token=access_token,
                    params={
                        "fields": f"mentioned_comment.comment_id({comment_id})"
                        f"{{text,username,timestamp,media{{id,{INSTAGRAM_MEDIA_FIELDS}}}}}"
                    },
                ),
            )
            comment = (data or {}).get("mentioned_comment") or {}
            if comment.get("media"):
                media = comment["media"]
                items.append(instagram_media_item(media, f"On {media.get('username') or 'their'}'s post"))
            if comment:
                items.append(
                    item(
                        "mention",
                        "Mentioned you in a comment",
                        text=comment.get("text", ""),
                        author=comment.get("username", ""),
                    )
                )
            return items
        if media_id:
            data = _attempt(
                "mentioned post",
                platform,
                lambda: _get(
                    request,
                    f"{base_url}/{ig_user_id}",
                    access_token=access_token,
                    params={"fields": f"mentioned_media.media_id({media_id}){{{INSTAGRAM_MEDIA_FIELDS}}}"},
                ),
            )
            media = (data or {}).get("mentioned_media") or {}
            if media:
                items.append(instagram_media_item(media, "Mentioned you in their post", role="mention"))
            return items

    if media_id:
        data = _attempt(
            "post",
            platform,
            lambda: _get(
                request, f"{base_url}/{media_id}", access_token=access_token, params={"fields": INSTAGRAM_MEDIA_FIELDS}
            ),
        )
        if data:
            own = message_type == "comment"
            items.append(instagram_media_item(data, "On your post" if own else "Their post"))
    parent_id = str(extra.get("parent_id") or "")
    if message_type == "comment" and parent_id and parent_id != media_id:
        data = _attempt(
            "parent comment",
            platform,
            lambda: _get(
                request, f"{base_url}/{parent_id}", access_token=access_token, params={"fields": "text,username"}
            ),
        )
        if data:
            items.append(item("parent", "In reply to", text=data.get("text", ""), author=data.get("username", "")))
    return items


def instagram_dm_context(request, *, base_url, ig_user_id, access_token, extra, platform) -> list[dict]:
    """Shared posts of the account's own are looked up so their caption and picture show."""
    items = dm_items(extra, platform=platform)
    shortcodes: dict[str, dict] = {}
    for entry in items:
        match = INSTAGRAM_SHORTCODE.search(entry["link"]) if entry["role"] == "share" else None
        if match:
            shortcodes[match.group(1)] = entry
    if shortcodes and ig_user_id:
        data = _attempt(
            "own media for a shared post",
            platform,
            lambda: _get(
                request,
                f"{base_url}/{ig_user_id}/media",
                access_token=access_token,
                params={"fields": f"shortcode,{INSTAGRAM_MEDIA_FIELDS}", "limit": 100},
            ),
        )
        for media in (data or {}).get("data", []):
            shared = shortcodes.get(str(media.get("shortcode") or ""))
            if shared:
                own = instagram_media_item(media, "Shared your post", role="share")
                shared.update({k: v for k, v in own.items() if v})
    return items


# --- Direct messages (Instagram and Messenger) ------------------------------

STORY_GONE = "Instagram no longer provides this story (stories expire after 24 hours)."


def _share_label(kind: str, link: str) -> str:
    if kind in {"ig_reel", "reel"} or "/reel" in link:
        return "Shared a Reel"
    if "/stories/" in link:
        return "Shared a story"
    return "Shared a post"


def dm_items(extra: dict, *, platform: str = "") -> list[dict]:
    """What a DM answers or carries, from the poll's fields or the webhook's payload.

    Polls ask for ``shares``, ``story`` and ``reply_to`` (kept by ``dm_extra`` as
    ``dm_context``); webhooks carry typed attachments and ``reply_to`` inside
    ``message``. Plain images, videos and audio stay attachments.
    """
    extra = extra or {}
    items: list[dict] = []
    polled = extra.get("dm_context") or {}
    message = extra.get("message")
    raw: dict = message if isinstance(message, dict) else {}

    story = polled.get("story") or {}
    if isinstance(story, dict):
        for key, label in (("reply_to", "Replied to your story"), ("mention", "Mentioned you in their story")):
            part = story.get(key)
            if isinstance(part, dict):
                link = safe_url(part.get("link"))
                items.append(item("story", label, image=link, text="" if link else STORY_GONE))
    for share in polled.get("shares") or []:
        link = safe_url((share or {}).get("link"))
        if link or share.get("name") or share.get("description"):
            items.append(
                item(
                    "share", _share_label("", link), text=share.get("name") or share.get("description") or "", link=link
                )
            )

    reply_to = raw.get("reply_to") or {}
    if isinstance(reply_to.get("story"), dict):
        link = safe_url(reply_to["story"].get("url"))
        items.append(item("story", "Replied to your story", image=link, text="" if link else STORY_GONE))
    for attachment in raw.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        kind = str(attachment.get("type") or "")
        payload_raw = attachment.get("payload")
        payload: dict = payload_raw if isinstance(payload_raw, dict) else {}
        url = safe_url(payload.get("url"))
        if kind == "story_mention":
            items.append(item("story", "Mentioned you in their story", image=url, text="" if url else STORY_GONE))
        elif kind in {"share", "ig_reel", "reel", "ig_post", "template", "fallback"}:
            items.append(
                item(
                    "share",
                    _share_label(kind, url),
                    text=payload.get("title") or attachment.get("title") or "",
                    video=url if kind in {"ig_reel", "reel"} else "",
                    link=url if kind not in {"ig_reel", "reel"} else "",
                )
            )
    return items


def reply_to_mid(extra: dict) -> str:
    """The message id a DM quotes, from either the poll or the webhook."""
    extra = extra or {}
    polled = (extra.get("dm_context") or {}).get("reply_to") or {}
    raw = (extra.get("message") or {}).get("reply_to") if isinstance(extra.get("message"), dict) else {}
    for source in (polled, raw or {}):
        mid = source.get("mid") or source.get("id") if isinstance(source, dict) else ""
        if mid:
            return str(mid)
    return ""


# --- Facebook ---------------------------------------------------------------


def facebook_context(request, *, base_url, access_token, message_type, extra, platform) -> list[dict]:
    extra = extra or {}
    if message_type == "dm":
        return dm_items(extra, platform=platform)
    items: list[dict] = []
    post_id = str(extra.get("post_id") or "")
    if post_id:
        data = _attempt(
            "post",
            platform,
            lambda: _get(
                request,
                f"{base_url}/{post_id}",
                access_token=access_token,
                params={"fields": "message,full_picture,permalink_url,from"},
            ),
        )
        if data:
            label = "On your post" if message_type == "comment" else "Their post"
            items.append(
                item(
                    "post" if message_type == "comment" else "mention",
                    label,
                    text=data.get("message", ""),
                    author=(data.get("from") or {}).get("name", ""),
                    image=data.get("full_picture", ""),
                    link=data.get("permalink_url", ""),
                )
            )
    parent_id = str(extra.get("parent_id") or "")
    if message_type == "comment" and parent_id and parent_id != post_id:
        data = _attempt(
            "parent comment",
            platform,
            lambda: _get(
                request, f"{base_url}/{parent_id}", access_token=access_token, params={"fields": "message,from"}
            ),
        )
        if data:
            items.append(
                item(
                    "parent",
                    "In reply to",
                    text=data.get("message", ""),
                    author=(data.get("from") or {}).get("name", ""),
                )
            )
    return items


# --- YouTube ----------------------------------------------------------------


def youtube_context(request, *, base_url, access_token, message_type, extra, platform) -> list[dict]:
    extra = extra or {}
    items: list[dict] = []
    video_id = str(extra.get("video_id") or "")
    if video_id:
        data = _attempt(
            "video",
            platform,
            lambda: _get(
                request, f"{base_url}/videos", access_token=access_token, params={"part": "snippet", "id": video_id}
            ),
        )
        for video in (data or {}).get("items", [])[:1]:
            snippet = video.get("snippet") or {}
            thumbs = snippet.get("thumbnails") or {}
            thumb = (thumbs.get("medium") or thumbs.get("high") or thumbs.get("default") or {}).get("url", "")
            text = snippet.get("title", "")
            items.append(
                item(
                    "post",
                    "On your video",
                    text=text,
                    author=snippet.get("channelTitle", ""),
                    image=thumb,
                    link=f"https://www.youtube.com/watch?v={video_id}",
                )
            )
    parent_id = str(extra.get("parent_id") or "")
    if parent_id:
        data = _attempt(
            "parent comment",
            platform,
            lambda: _get(
                request,
                f"{base_url}/comments",
                access_token=access_token,
                params={"part": "snippet", "id": parent_id, "textFormat": "plainText"},
            ),
        )
        for comment in (data or {}).get("items", [])[:1]:
            snippet = comment.get("snippet") or {}
            items.append(
                item(
                    "parent",
                    "In reply to",
                    text=snippet.get("textOriginal") or snippet.get("textDisplay", ""),
                    author=snippet.get("authorDisplayName", ""),
                )
            )
    return items


# --- LinkedIn ---------------------------------------------------------------


def linkedin_context(request, *, base_url, access_token, headers, message_type, extra, platform, encode) -> list[dict]:
    extra = extra or {}
    items: list[dict] = []
    post_urn = str(extra.get("post_urn") or "")
    if post_urn:
        data = _attempt(
            "post",
            platform,
            lambda: _get(
                request, f"{base_url}/rest/posts/{encode(post_urn)}", access_token=access_token, headers=headers
            ),
        )
        if data:
            items.append(
                item(
                    "post",
                    "On your post",
                    text=data.get("commentary", ""),
                    link=f"https://www.linkedin.com/feed/update/{post_urn}/",
                )
            )
    return items
