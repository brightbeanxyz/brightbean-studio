"""Show what an inbox item answers.

Comments show the post they were left on (and the comment they reply to),
mentions the post or comment that mentions the account, and direct messages
the story, post or earlier message they answer or share. The items are worked
out once, kept on the message as ``extra["inbox_context"]`` and refreshed
when older than ``REFRESH_AFTER`` (platform picture links expire), so opening
the inbox costs no platform calls most of the time.

What the dashboard already holds is used first: the team's own sent reply or an
earlier inbox item for a parent comment or a quoted DM, and the composer's
caption when the platform can't be asked. Everything else comes from the
provider's ``get_inbox_context``, best effort.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.utils import timezone

from providers.inbox_context import dm_items, item, reply_to_mid

from .models import InboxMessage, InboxReply

logger = logging.getLogger(__name__)

CONTEXT_KEY = "inbox_context"
CONTEXT_VERSION = 1
REFRESH_AFTER = timedelta(days=2)
# The Instagram webhook carries no words for a mention; the looked-up mention replaces this.
PLACEHOLDER_BODIES = {"You were mentioned on Instagram. Open the post to read the mention."}

# Where to read a direct message in full when the API leaves something out.
DM_APP_LINKS = {
    "instagram": ("Open in Instagram", "https://www.instagram.com/direct/inbox/"),
    "instagram_login": ("Open in Instagram", "https://www.instagram.com/direct/inbox/"),
    "facebook": ("Open in Meta Business Suite", "https://business.facebook.com/latest/inbox/all"),
}


def stored_items(message: InboxMessage) -> list[dict]:
    """The kept items, without any platform call (for lists and the API)."""
    stored = (message.extra or {}).get(CONTEXT_KEY) or {}
    items = stored.get("items") if isinstance(stored, dict) else None
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def is_fresh(message: InboxMessage) -> bool:
    stored = (message.extra or {}).get(CONTEXT_KEY) or {}
    if not isinstance(stored, dict) or stored.get("v") != CONTEXT_VERSION:
        return False
    try:
        at = datetime.fromisoformat(stored.get("at", ""))
    except (TypeError, ValueError):
        return False
    return timezone.now() - at < REFRESH_AFTER


def _parent_key(message: InboxMessage) -> str:
    extra = message.extra or {}
    if message.message_type != InboxMessage.MessageType.COMMENT:
        return ""
    parent = str(extra.get("parent_id") or "")
    if parent and parent in {str(extra.get("post_id") or ""), str(extra.get("stored_post_id") or "")}:
        return ""
    return parent


def _local_quote(message: InboxMessage, platform_id: str, *, dm: bool) -> dict | None:
    """A parent comment or quoted DM the dashboard already holds."""
    if not platform_id:
        return None
    account = message.social_account
    reply = (
        InboxReply.objects.filter(
            inbox_message__social_account=account, platform_reply_id=platform_id, status=InboxReply.Status.SENT
        )
        .only("body")
        .first()
    )
    if reply:
        label = "Replying to your message" if dm else "In reply to your reply"
        return item(
            "quoted" if dm else "parent",
            label,
            text=reply.body,
            author=account.account_name or account.account_handle or "",
        )
    earlier = (
        InboxMessage.objects.filter(social_account=account, platform_message_id=platform_id)
        .exclude(pk=message.pk)
        .only("body", "sender_name")
        .first()
    )
    if earlier:
        label = "Replying to their earlier message" if dm else "In reply to"
        return item("quoted" if dm else "parent", label, text=earlier.body, author=earlier.sender_name)
    return None


def _provider_items(message: InboxMessage, extra: dict) -> list[dict]:
    from apps.publisher.engine import _resolve_publish_credentials
    from providers import get_provider

    account = message.social_account
    try:
        provider = get_provider(account.platform, _resolve_publish_credentials(account))
    except Exception as exc:
        logger.info("Inbox context: no provider for %s (%s)", account.platform, type(exc).__name__)
        return []
    access_token = account.oauth_access_token
    # YouTube's access tokens last an hour; the Meta, Threads and LinkedIn ones are long-lived.
    if (
        account.platform == "youtube"
        and account.oauth_refresh_token
        and account.token_expires_within(timedelta(minutes=5))
    ):
        try:
            access_token = account.refresh_oauth_token(provider, enqueue_backfill=False)
        except Exception as exc:
            logger.info("Inbox context: token refresh failed (%s)", type(exc).__name__)
    try:
        items = provider.get_inbox_context(access_token, message.message_type, extra)
    except Exception as exc:
        logger.info("Inbox context: %s lookup failed (%s)", account.platform, type(exc).__name__)
        return []
    return [i for i in items or [] if isinstance(i, dict)]


def build_items(message: InboxMessage) -> list[dict]:
    """Work out the items for one message (platform calls allowed)."""
    extra = dict(message.extra or {})
    dm = message.message_type == InboxMessage.MessageType.DM
    local: list[dict] = []

    if dm:
        quoted = _local_quote(message, reply_to_mid(extra), dm=True)
        if quoted:
            local.append(quoted)
    else:
        parent = _local_quote(message, _parent_key(message), dm=False)
        if parent:
            local.append(parent)
            # Already known here: don't ask the platform for it again.
            extra.pop("parent_id", None)

    remote = _provider_items(message, extra)
    if dm and not remote and message.social_account.platform not in {"instagram", "instagram_login", "facebook"}:
        remote = dm_items(extra)

    items = [*remote, *local] if not dm else [*local, *remote]
    if not dm and not any(i.get("role") in {"post", "mention"} for i in items) and message.related_post_id:
        post = message.related_post
        caption = getattr(post, "effective_caption", "") or ""
        if caption:
            items.insert(0, item("post", "On your post", text=caption))
    # The post first, then what the item replies to.
    order = {"post": 0, "mention": 1, "share": 1, "story": 1, "parent": 2, "quoted": 2}
    items.sort(key=lambda i: order.get(str(i.get("role")), 3))
    return items


def refresh(message: InboxMessage, *, force: bool = False) -> list[dict]:
    """Fill or refresh the kept items; returns them. Never raises."""
    if not force and is_fresh(message):
        return stored_items(message)
    try:
        items = build_items(message)
    except Exception:
        logger.exception("Inbox context for message %s failed", message.pk)
        return stored_items(message)
    fields = ["extra"]
    current = InboxMessage.objects.filter(pk=message.pk).values_list("extra", flat=True).first()
    extra = dict(current if isinstance(current, dict) else message.extra or {})
    extra[CONTEXT_KEY] = {"v": CONTEXT_VERSION, "at": timezone.now().isoformat(), "items": items}
    message.extra = extra
    mention = next((i for i in items if i.get("role") == "mention" and i.get("text")), None)
    if mention and (message.body or "").strip() in PLACEHOLDER_BODIES:
        message.body = mention["text"]
        if mention.get("author") and message.sender_name in {"Instagram", "Unknown", ""}:
            message.sender_name = mention["author"]
            fields.append("sender_name")
        fields.append("body")
    InboxMessage.objects.filter(pk=message.pk).update(**{f: getattr(message, f) for f in fields})
    return items


def dm_app_link(message: InboxMessage) -> tuple[str, str] | None:
    if message.message_type != InboxMessage.MessageType.DM:
        return None
    return DM_APP_LINKS.get(message.social_account.platform)
