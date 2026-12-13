"""Group Meta-style DMs into one conversation per sender.

BrightBean stores one InboxMessage per inbound platform message. The inbox
feed historically listed each row separately. For DMs we collapse by
(social_account, sender peer id) so one person is one conversation.
Comments / mentions / reviews stay one-row-per-message.
"""

from __future__ import annotations

from collections import OrderedDict

from django.db.models import Q

from providers.meta_messaging import resolve_recipient_id

from .models import InboxMessage, InboxReply, InternalNote


def dm_peer_id(message: InboxMessage) -> str:
    """Stable customer id for a DM (PSID / IGSID / handle)."""
    extra = message.extra or {}
    return str(
        resolve_recipient_id(extra)
        or extra.get("sender_id")
        or (extra.get("sender") or {}).get("id")
        or message.sender_handle
        or ""
    ).strip()


def dm_conversation_key(message: InboxMessage) -> tuple | None:
    if message.message_type != InboxMessage.MessageType.DM:
        return None
    peer = dm_peer_id(message)
    if not peer:
        return None
    return (str(message.social_account_id), peer)


def dm_thread_queryset(message: InboxMessage):
    """All inbound DMs in the same conversation as ``message``."""
    peer = dm_peer_id(message)
    if message.message_type != InboxMessage.MessageType.DM or not peer:
        return InboxMessage.objects.filter(pk=message.pk)
    return (
        InboxMessage.objects.filter(
            workspace_id=message.workspace_id,
            social_account_id=message.social_account_id,
            message_type=InboxMessage.MessageType.DM,
        )
        .filter(
            Q(sender_handle=peer)
            | Q(extra__recipient_id=peer)
            | Q(extra__sender_id=peer)
            | Q(extra__sender__id=peer)
            | Q(extra__from__id=peer)
        )
        .select_related("social_account", "assigned_to")
        .order_by("received_at", "created_at")
    )


def latest_dm_in_thread(message: InboxMessage) -> InboxMessage:
    thread = list(dm_thread_queryset(message))
    return thread[-1] if thread else message


def collapse_dm_feed(messages, *, limit: int):
    """Collapse DM rows that share a peer into the latest message.

    Non-DM rows pass through unchanged. Preserves newest-first order of the
    *conversation* (by latest activity in the group).
    """
    groups: OrderedDict[tuple | str, dict] = OrderedDict()
    passthrough_order: list[tuple[str, object]] = []

    for msg in messages:
        key = dm_conversation_key(msg)
        if key is None:
            passthrough_order.append(("single", msg))
            continue
        bucket = groups.get(key)
        if bucket is None:
            groups[key] = {"latest": msg, "count": 1, "has_unread": msg.status == InboxMessage.Status.UNREAD}
            passthrough_order.append(("dm", key))
            continue
        bucket["count"] += 1
        if msg.status == InboxMessage.Status.UNREAD:
            bucket["has_unread"] = True
        # messages arrive newest-first; keep first as latest
        # if somehow older comes first, prefer newer received_at
        if msg.received_at > bucket["latest"].received_at:
            bucket["latest"] = msg

    out = []
    for kind, ref in passthrough_order:
        if kind == "single":
            msg = ref
            msg.dm_thread_count = 1
            msg.dm_conversation = False
            out.append(msg)
        else:
            bucket = groups[ref]
            msg = bucket["latest"]
            msg.dm_thread_count = bucket["count"]
            msg.dm_conversation = True
            if bucket["has_unread"] and msg.status != InboxMessage.Status.UNREAD:
                # Surface unread in the list even if the latest row was already opened.
                msg.list_status_unread = True
            else:
                msg.list_status_unread = msg.status == InboxMessage.Status.UNREAD
            out.append(msg)
        if len(out) >= limit:
            break
    return out


def build_dm_conversation_thread(message: InboxMessage):
    """Chronological customer messages + our replies/notes for a DM conversation.

    Returns a list of (kind, obj, timestamp) where kind is
    ``inbound`` | ``reply`` | ``note``.
    """
    inbound = list(dm_thread_queryset(message))
    inbound_ids = [m.id for m in inbound]
    replies = list(
        InboxReply.objects.filter(inbox_message_id__in=inbound_ids)
        .select_related("author", "inbox_message")
        .order_by("created_at")
    )
    notes = list(
        InternalNote.objects.filter(inbox_message_id__in=inbound_ids)
        .select_related("author")
        .order_by("created_at")
    )
    sent_replies = [r for r in replies if r.status == InboxReply.Status.SENT]
    draft_replies = [r for r in replies if r.status != InboxReply.Status.SENT]

    thread = []
    for m in inbound:
        thread.append(("inbound", m, m.received_at))
    for r in sent_replies:
        thread.append(("reply", r, r.sent_at or r.created_at))
    for n in notes:
        thread.append(("note", n, n.created_at))
    thread.sort(key=lambda x: x[2])
    return thread, draft_replies, inbound


def sync_dm_thread_status(message: InboxMessage, status: str) -> int:
    """Apply status to every DM in the conversation. Returns rows updated."""
    if message.message_type != InboxMessage.MessageType.DM:
        return 0
    return dm_thread_queryset(message).exclude(status=status).update(status=status)
