"""Group DMs into one conversation per customer.

BrightBean stores one InboxMessage per inbound platform message. For DMs the
feed shows one row per conversation, keyed by (social_account, sender_handle):
every DM ingestion path (webhook and poll) stores the customer's page-scoped id
(PSID / IGSID) there, and those ids are only unique per account, so the same
person on a Facebook Page and its Instagram account stays two conversations.
The business's own messages are never stored as InboxMessage (echoes and
own-sender messages are dropped at ingestion); our replies are InboxReply rows
on one of the customer's messages, so they belong to the customer's thread.

Comments, mentions and reviews stay one row per message.
"""

from __future__ import annotations

from django.db.models import Count, Exists, OuterRef, Q

from .models import InboxMessage, InboxReply, InternalNote
from .reply_policy import recipient_id

DM = InboxMessage.MessageType.DM


def collapse_dm_conversations(qs):
    """Keep only the newest message of each DM conversation in ``qs``.

    Done in the database so the feed still pages by conversation: a customer
    who sent hundreds of messages takes one row, not the whole first page.
    "Newest" is among the rows ``qs`` matches, so filters (status, search,
    dates) pick the newest *matching* message of a conversation.
    """
    newer_in_conversation = qs.filter(
        message_type=DM,
        social_account_id=OuterRef("social_account_id"),
        sender_handle=OuterRef("sender_handle"),
    ).filter(Q(received_at__gt=OuterRef("received_at")) | Q(received_at=OuterRef("received_at"), pk__gt=OuterRef("pk")))
    return qs.filter(~Q(message_type=DM) | Q(sender_handle="") | ~Exists(newer_in_conversation))


def annotate_dm_conversations(messages, workspace) -> list:
    """Set ``dm_thread_count`` and ``list_status_unread`` on feed rows.

    One aggregate query for the whole page. Counts cover the full
    conversation, whatever the feed filters, matching the detail panel.
    """
    messages = list(messages)
    keys = {(m.social_account_id, m.sender_handle) for m in messages if m.message_type == DM and m.sender_handle}
    stats = {}
    if keys:
        rows = (
            InboxMessage.objects.filter(
                workspace=workspace,
                message_type=DM,
                social_account_id__in={account_id for account_id, _ in keys},
                sender_handle__in={handle for _, handle in keys},
            )
            .values_list("social_account_id", "sender_handle")
            .annotate(total=Count("pk"), unread=Count("pk", filter=Q(status=InboxMessage.Status.UNREAD)))
            .order_by()
        )
        stats = {(account_id, handle): (total, unread) for account_id, handle, total, unread in rows}
    for message in messages:
        key = (message.social_account_id, message.sender_handle) if message.message_type == DM else None
        total, unread = stats.get(key, (1, 0))
        message.dm_thread_count = total
        # Surface unread in the list even if the newest row was already opened.
        message.list_status_unread = message.status == InboxMessage.Status.UNREAD or unread > 0
    return messages


def dm_conversation_filter(selected) -> Q:
    """Rows of ``selected`` plus every DM in the same conversation as one of them."""
    condition = Q(pk__in=list(selected.values_list("pk", flat=True)))
    pairs = selected.filter(message_type=DM).exclude(sender_handle="").values_list("social_account_id", "sender_handle")
    for account_id, handle in pairs.distinct():
        condition |= Q(message_type=DM, social_account_id=account_id, sender_handle=handle)
    return condition


def dm_thread_queryset(message: InboxMessage):
    """All inbound DMs in the same conversation as ``message``.

    Matches the customer the same way the reply-window check does, so legacy
    rows whose id only lives in ``extra`` still join their conversation.
    """
    peer = str(recipient_id(message) or "").strip()
    if message.message_type != DM or not peer:
        return InboxMessage.objects.filter(pk=message.pk)
    return (
        InboxMessage.objects.filter(
            workspace_id=message.workspace_id,
            social_account_id=message.social_account_id,
            message_type=DM,
        )
        .filter(
            Q(pk=message.pk)
            | Q(sender_handle=peer)
            | Q(extra__recipient_id=peer)
            | Q(extra__sender_id=peer)
            | Q(extra__sender__id=peer)
            | Q(extra__from__id=peer)
        )
        .select_related("social_account", "assigned_to")
        .order_by("received_at", "created_at")
    )


def build_dm_conversation_thread(message: InboxMessage):
    """Chronological customer messages + our replies/notes for a DM conversation.

    Returns ``(thread, draft_replies, inbound)``: ``thread`` is a list of
    ``(kind, obj, timestamp)`` where kind is ``inbound`` | ``reply`` | ``note``,
    and ``inbound`` is the customer's messages, oldest first.
    """
    inbound = list(dm_thread_queryset(message))
    inbound_ids = [m.id for m in inbound]
    replies = list(
        InboxReply.objects.filter(inbox_message_id__in=inbound_ids).select_related("author").order_by("created_at")
    )
    notes = list(
        InternalNote.objects.filter(inbox_message_id__in=inbound_ids).select_related("author").order_by("created_at")
    )
    sent_replies = [r for r in replies if r.status == InboxReply.Status.SENT]
    draft_replies = [r for r in replies if r.status != InboxReply.Status.SENT]

    thread = [("inbound", m, m.received_at) for m in inbound]
    thread += [("reply", r, r.sent_at or r.created_at) for r in sent_replies]
    thread += [("note", n, n.created_at) for n in notes]
    thread.sort(key=lambda x: x[2])
    return thread, draft_replies, inbound


def sync_dm_thread_status(message: InboxMessage, status: str) -> int:
    """Apply status to every DM in the conversation. Returns rows updated."""
    if message.message_type != DM:
        return 0
    return dm_thread_queryset(message).exclude(status=status).update(status=status)
