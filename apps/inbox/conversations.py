"""Group DMs into one conversation per customer.

BrightBean stores one InboxMessage per inbound platform message. For DMs the
feed shows one row per conversation, keyed by (social_account, sender_handle):
every DM ingestion path (webhook and poll) stores the customer's page-scoped id
(PSID / IGSID) there, and those ids are only unique per account, so the same
person on a Facebook Page and its Instagram account stays two conversations.
The business's own messages are never stored as InboxMessage (echoes and
own-sender messages are dropped at ingestion); our replies are InboxReply rows
on one of the customer's messages, so they belong to the customer's thread.

Rows without a usable handle stand alone: a blank handle, and the Page's own
id on outbound messages Facebook polling imported before it skipped them.
Grouping those would merge every customer the Page answered into one thread.
``dm_peer_id`` and ``groupable_dm_q`` are the one definition of the key, used
by the feed, its counts, the detail panel and every update to a conversation.

Comments, mentions and reviews stay one row per message.
"""

from __future__ import annotations

from datetime import timedelta

from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

from .models import InboxMessage, InboxReply, InternalNote

DM = InboxMessage.MessageType.DM

# A pause longer than this starts a new group of chat bubbles (with its own
# timestamp) even when the same side keeps writing.
DM_GROUP_GAP = timedelta(minutes=15)


def groupable_dm_q() -> Q:
    """DM rows that belong to a conversation keyed by their ``sender_handle``."""
    return (
        Q(message_type=DM)
        & ~Q(sender_handle="")
        & ~Q(sender_handle=F("social_account__account_platform_id"))
        & ~Q(sender_handle=F("social_account__webhook_target_id"))
    )


def dm_peer_id(message: InboxMessage) -> str:
    """The customer id ``message``'s conversation is keyed on, or "" if it stands alone.

    The Python twin of ``groupable_dm_q``.
    """
    if message.message_type != DM or not message.sender_handle:
        return ""
    account = message.social_account
    if message.sender_handle in {account.account_platform_id, account.webhook_target_id}:
        return ""
    return message.sender_handle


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
    return qs.filter(~groupable_dm_q() | ~Exists(newer_in_conversation))


def filter_archive_view(qs, workspace_id, *, archived=False):
    """Separate active and archived rows, including DM conversations.

    A new incoming DM reopens its conversation. Historical archived DMs
    must not make that reopened conversation appear in both folders.
    """
    newest = (
        InboxMessage.objects.filter(
            workspace_id=workspace_id,
            message_type=DM,
            social_account_id=OuterRef("social_account_id"),
            sender_handle=OuterRef("sender_handle"),
        )
        .order_by("-received_at", "-pk")
        .values("status")[:1]
    )
    qs = qs.alias(latest_dm_status=Subquery(newest))
    archived_status = InboxMessage.Status.ARCHIVED
    if archived:
        return qs.filter(status=archived_status).filter(
            ~groupable_dm_q() | Q(latest_dm_status=archived_status)
        )
    return qs.exclude(status=archived_status).exclude(
        groupable_dm_q() & Q(latest_dm_status=archived_status)
    )


def annotate_dm_conversations(messages, workspace) -> list:
    """Set ``dm_thread_count``, ``dm_unread_count`` and ``list_status_unread`` on feed rows.

    One aggregate query for the whole page. Counts cover the full
    conversation, whatever the feed filters, matching the detail panel.
    """
    messages = list(messages)
    peers = {m.pk: dm_peer_id(m) for m in messages}
    keys = {(m.social_account_id, peers[m.pk]) for m in messages if peers[m.pk]}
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
        peer = peers[message.pk]
        total, unread = stats.get((message.social_account_id, peer), (1, 0)) if peer else (1, 0)
        message.dm_thread_count = total
        message.dm_unread_count = unread
        # Surface unread in the list even if the newest row was already opened.
        message.list_status_unread = message.status == InboxMessage.Status.UNREAD or unread > 0
    return messages


def dm_conversation_filter(selected) -> Q:
    """Rows of ``selected`` plus every DM in the same conversation as one of them."""
    condition = Q(pk__in=list(selected.values_list("pk", flat=True)))
    pairs = selected.filter(groupable_dm_q()).values_list("social_account_id", "sender_handle")
    for account_id, handle in pairs.distinct():
        condition |= Q(message_type=DM, social_account_id=account_id, sender_handle=handle)
    return condition


def dm_thread_queryset(message: InboxMessage):
    """All inbound DMs in the same conversation as ``message``, oldest first.

    Ordered like ``collapse_dm_conversations`` picks the newest (``received_at``,
    then pk), so the last row here is the one the feed shows.
    """
    peer = dm_peer_id(message)
    if peer:
        qs = InboxMessage.objects.filter(
            workspace_id=message.workspace_id,
            social_account_id=message.social_account_id,
            message_type=DM,
            sender_handle=peer,
        )
    else:
        qs = InboxMessage.objects.filter(pk=message.pk)
    return qs.select_related("social_account", "assigned_to").order_by("received_at", "pk")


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


def _dm_thread_sender(kind, obj):
    if kind == "inbound":
        return (kind,)
    return (kind, obj.author_id)


def group_dm_thread(thread):
    """Add a ``starts_group`` flag to each ``(kind, obj, timestamp)`` of a DM thread.

    A group is a run of messages from one sender (the customer, or one team
    member's replies or notes) without a pause longer than ``DM_GROUP_GAP``.
    The panel shows a timestamp only where a group starts.
    """
    grouped = []
    previous_sender = previous_at = None
    for kind, obj, timestamp in thread:
        sender = _dm_thread_sender(kind, obj)
        starts_group = (
            previous_at is None
            or sender != previous_sender
            or timestamp is None
            or timestamp - previous_at > DM_GROUP_GAP
        )
        grouped.append((kind, obj, timestamp, starts_group))
        previous_sender, previous_at = sender, timestamp
    return grouped


def dm_item_starts_group(message: InboxMessage, kind: str, obj) -> bool:
    """Whether a reply/note just added to ``message``'s conversation starts a group.

    For the single item the composer appends to an open thread: only the
    item just before it in the thread matters, so look up that one item per
    kind instead of loading the whole conversation.
    """
    at = (obj.sent_at or obj.created_at) if kind == "reply" else obj.created_at
    inbound = dm_thread_queryset(message)
    before = []
    customer = inbound.filter(received_at__lte=at).order_by("-received_at", "-pk").first()
    if customer:
        before.append(("inbound", customer, customer.received_at))
    reply = (
        InboxReply.objects.filter(inbox_message__in=inbound.values("pk"), status=InboxReply.Status.SENT)
        .exclude(pk=obj.pk)
        .annotate(at=Coalesce("sent_at", "created_at"))
        .filter(at__lte=at)
        .order_by("-at")
        .first()
    )
    if reply:
        before.append(("reply", reply, reply.at))
    note = (
        InternalNote.objects.filter(inbox_message__in=inbound.values("pk"), created_at__lte=at)
        .exclude(pk=obj.pk)
        .order_by("-created_at")
        .first()
    )
    if note:
        before.append(("note", note, note.created_at))
    # The thread sorts stably on time from inbound, replies, notes: the last of
    # these on a tie is the one drawn just before the new item.
    previous = max(enumerate(before), key=lambda item: (item[1][2], item[0]), default=None)
    thread = [previous[1]] if previous else []
    return group_dm_thread([*thread, (kind, obj, at)])[-1][3]


def inherit_dm_assignee(message: InboxMessage) -> None:
    """Give a newly ingested DM the assignee of the conversation it joins.

    Assignment is stored per row, so without this the customer's next message
    arrives unassigned, becomes the conversation's newest row and silently
    unassigns the chat. Call it before notifying, so the assignee is told.
    """
    if not dm_peer_id(message):
        return
    assignee_id = (
        dm_thread_queryset(message)
        .exclude(pk=message.pk)
        .order_by("-received_at", "-pk")
        .values_list("assigned_to_id", flat=True)
        .first()
    )
    if assignee_id:
        message.assigned_to_id = assignee_id
        message.save(update_fields=["assigned_to"])


def sync_dm_thread_status(message: InboxMessage, status: str) -> int:
    """Apply status to every DM in the conversation. Returns rows updated."""
    if message.message_type != DM:
        return 0
    return dm_thread_queryset(message).exclude(status=status).update(status=status)
