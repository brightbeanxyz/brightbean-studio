"""Views for the Unified Social Inbox (F-3.1)."""

import logging
import uuid

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from apps.analytics.services import platform_name
from apps.members.decorators import require_permission
from apps.members.models import WorkspaceMembership
from apps.notifications.engine import notify
from apps.notifications.models import EventType
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

from . import services as inbox_services
from .conversations import (
    annotate_dm_conversations,
    build_dm_conversation_thread,
    collapse_dm_conversations,
    dm_conversation_filter,
    dm_item_starts_group,
    dm_thread_queryset,
    group_dm_thread,
    sync_dm_thread_status,
)
from .forms import (
    AssignForm,
    BulkActionForm,
    InternalNoteForm,
    ReplyForm,
    SavedReplyForm,
    SentimentForm,
    SLAConfigForm,
    StatusForm,
)
from .models import (
    InboxMessage,
    InboxReply,
    InboxSLAConfig,
    InternalNote,
    SavedReply,
)

logger = logging.getLogger(__name__)

MESSAGES_PER_PAGE = 50


def _detail_context(workspace, message, *, actor=None):
    """Build the full context needed for the message detail panel."""
    sla_config = InboxSLAConfig.objects.filter(workspace=workspace, is_active=True).first()
    saved_replies = SavedReply.objects.for_workspace(workspace.id)
    team_members = WorkspaceMembership.objects.filter(
        workspace=workspace,
    ).select_related("user")
    child_messages = InboxMessage.objects.filter(parent_message=message).select_related("social_account")

    dm_conversation = message.message_type == InboxMessage.MessageType.DM
    if dm_conversation:
        # One conversation = every inbound DM from this customer on this
        # account, plus our replies/notes on any of them. Replies, status and
        # assignment act on the newest message, whichever row was opened.
        thread, draft_replies, inbound = build_dm_conversation_thread(message)
        thread = group_dm_thread(thread)
        message = inbound[-1] if inbound else message
    else:
        inbound = [message]
        replies = list(message.replies.select_related("author"))
        notes = list(message.internal_notes.select_related("author"))
        # Sent replies sit in the chronological thread; drafts (and failed
        # sends awaiting a retry) are pending work, surfaced by the composer.
        sent_replies = [r for r in replies if r.status == InboxReply.Status.SENT]
        draft_replies = [r for r in replies if r.status != InboxReply.Status.SENT]
        thread = sorted(
            [("reply", r, r.sent_at or r.created_at) for r in sent_replies]
            + [("note", n, n.created_at) for n in notes],
            key=lambda x: x[2],
        )
    return {
        "workspace": workspace,
        "message": message,
        "thread": thread,
        "draft_replies": draft_replies,
        "child_messages": child_messages,
        "sla_config": sla_config,
        "saved_replies": saved_replies,
        "team_members": team_members,
        "reply_form": ReplyForm(),
        "note_form": InternalNoteForm(),
        "status_choices": InboxMessage.Status.choices,
        "attachments": message.attachments,
        "reply_eligibility": inbox_services.reply_eligibility(message, origin="web_inbox", actor=actor),
        "dm_conversation": dm_conversation,
        "dm_inbound_count": len(inbound),
        "can_hide_comment": inbox_services.can_hide_comment(message),
        "can_delete_comment": inbox_services.can_delete_comment(message),
        "platform_name": platform_name(message.social_account),
    }


def _appended_item_context(message, kind, obj):
    """Context for a reply/note the composer appends to the open thread.

    In a DM conversation it is drawn as a chat bubble like the rest of the
    thread, with a timestamp only if it starts a new group.
    """
    if message.message_type != InboxMessage.MessageType.DM:
        return {"dm_conversation": False}
    return {"dm_conversation": True, "starts_group": dm_item_starts_group(message, kind, obj)}


def _get_workspace(request, workspace_id):
    """Resolve workspace and enforce membership check."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if not request.user.is_authenticated:
        raise PermissionDenied("Authentication required.")
    has_membership = WorkspaceMembership.objects.filter(
        user=request.user,
        workspace=workspace,
    ).exists()
    if not has_membership:
        raise PermissionDenied("You are not a member of this workspace.")
    return workspace


# --- Main Feed ---


def _feed_page(qs, workspace):
    """First page of the feed, one row per DM conversation."""
    return annotate_dm_conversations(collapse_dm_conversations(qs)[:MESSAGES_PER_PAGE], workspace)


def _filter_values(request, name):
    """Selected values for a filter, without the blanks.

    Every filter dropdown submits its field even when "All ..." is chosen, as an
    empty string. Treating that as a value matched no message at all.
    """
    return [value for value in request.GET.getlist(name) if value]


def _uuid_filter_values(request, name):
    """Selected ids for a filter, keeping only well-formed UUIDs.

    A stale bookmark or a hand-edited URL is just a filter that doesn't apply,
    not a reason to answer 500 (the UUID column rejects the value outright).
    """
    values = []
    for value in _filter_values(request, name):
        try:
            values.append(uuid.UUID(value))
        except ValueError:
            continue
    return values


def _date_filter_value(request, name):
    """A ``YYYY-MM-DD`` filter value as a date, or None when absent or invalid."""
    try:
        return parse_date(request.GET.get(name, "").strip())
    except ValueError:  # well-formed but impossible, like 2026-13-45
        return None


@login_required
@require_permission("use_inbox")
def inbox_feed(request, workspace_id):
    """Main inbox feed with filtering, pagination, and split-panel layout."""
    workspace = _get_workspace(request, workspace_id)
    sync_queued = False
    if not request.htmx:
        # Opening the inbox, not a filter or page change inside it: catch up
        # channels whose routine poll may be hours away (``youtube_cadence``).
        # The page then asks ``inbox_sync_status`` until that sync is done,
        # and reloads its list.
        from .tasks import request_inbox_sync

        sync_queued = request_inbox_sync(workspace.id)

    qs = InboxMessage.objects.for_workspace(workspace.id).select_related("social_account", "assigned_to")

    # View shortcuts
    view = request.GET.get("view", "all")
    if view == "mine":
        qs = qs.filter(assigned_to=request.user)
    elif view == "unassigned":
        qs = qs.filter(assigned_to__isnull=True)

    # Filters
    platforms = _filter_values(request, "platform")
    if platforms:
        qs = qs.filter(social_account__platform__in=platforms)

    accounts = _uuid_filter_values(request, "account")
    if accounts:
        qs = qs.filter(social_account_id__in=accounts)

    types = _filter_values(request, "type")
    if types:
        qs = qs.filter(message_type__in=types)

    statuses = _filter_values(request, "status")
    if statuses:
        qs = qs.filter(status__in=statuses)

    assigned = request.GET.get("assigned")
    if assigned == "unassigned":
        qs = qs.filter(assigned_to__isnull=True)
    elif assignees := _uuid_filter_values(request, "assigned"):
        qs = qs.filter(assigned_to_id=assignees[0])

    sentiments = _filter_values(request, "sentiment")
    if sentiments:
        qs = qs.filter(sentiment__in=sentiments)

    date_from = _date_filter_value(request, "date_from")
    if date_from:
        qs = qs.filter(received_at__date__gte=date_from)

    date_to = _date_filter_value(request, "date_to")
    if date_to:
        qs = qs.filter(received_at__date__lte=date_to)

    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(body__icontains=q) | Q(sender_name__icontains=q) | Q(sender_handle__icontains=q))

    messages = _feed_page(qs, workspace)

    # SLA config for countdown display
    sla_config = InboxSLAConfig.objects.filter(workspace=workspace, is_active=True).first()

    # Team members for assignment dropdown
    team_members = WorkspaceMembership.objects.filter(
        workspace=workspace,
    ).select_related("user")

    # Connected accounts for filter dropdown
    social_accounts = SocialAccount.objects.filter(
        workspace=workspace,
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )

    context = {
        "workspace": workspace,
        "inbox_messages": messages,
        "sla_config": sla_config,
        "team_members": team_members,
        "social_accounts": social_accounts,
        "current_view": view,
        "inbox_sync_queued_at": int(timezone.now().timestamp()) if sync_queued else None,
        "active_filters": {
            "platform": platforms,
            # Strings, as the request carried them, so templates compare them
            # against option values without caring that they were validated.
            "account": [str(account_id) for account_id in accounts],
            "type": types,
            "status": statuses,
            "assigned": assigned,
            "sentiment": sentiments,
            "date_from": date_from.isoformat() if date_from else "",
            "date_to": date_to.isoformat() if date_to else "",
            "q": q,
        },
    }

    if request.htmx:
        return render(request, "inbox/partials/_message_list.html", context)
    return render(request, "inbox/feed.html", context)


# How long an open inbox waits on the sync its opening queued. The task runs on
# the one general worker slot, which may first finish a routine inbox cycle or
# another long task, so minutes rather than seconds.
_OPEN_SYNC_WATCH_SECONDS = 10 * 60


@login_required
@require_permission("use_inbox")
def inbox_sync_status(request, workspace_id):
    """Whether the sync queued on opening the inbox is done (polled by HTMX).

    204 while it is queued or running. Then 286, which stops HTMX polling, with
    an ``inboxSynced`` event that reloads the open list; the reload is an HTMX
    request, so it queues no other poll. Ten minutes on, 286 with no event.
    """
    from background_task.models import Task

    workspace = _get_workspace(request, workspace_id)
    try:
        queued_at = float(request.GET.get("since", ""))
    except ValueError:
        queued_at = 0.0
    if timezone.now().timestamp() - queued_at > _OPEN_SYNC_WATCH_SECONDS:
        return HttpResponse(status=286)
    if Task.objects.filter(
        task_name="apps.inbox.tasks.sync_workspace_inbox_now", task_params__contains=str(workspace.id)
    ).exists():
        return HttpResponse(status=204)
    response = HttpResponse(status=286)
    response["HX-Trigger"] = "inboxSynced"
    return response


# --- Message Detail ---


@login_required
@require_permission("use_inbox")
def message_detail(request, workspace_id, message_id):
    """Message detail with thread, replies, notes, and reply composer."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(
        InboxMessage.objects.select_related("social_account", "assigned_to"),
        id=message_id,
        workspace=workspace,
    )

    # Mark conversation as read → open (all DMs from this peer, or just this row)
    if message.message_type == InboxMessage.MessageType.DM:
        dm_thread_queryset(message).filter(status=InboxMessage.Status.UNREAD).update(status=InboxMessage.Status.OPEN)
        message.refresh_from_db()
    elif message.status == InboxMessage.Status.UNREAD:
        message.status = InboxMessage.Status.OPEN
        message.save(update_fields=["status"])

    context = _detail_context(workspace, message, actor=request.user)

    if request.htmx:
        return render(request, "inbox/partials/_message_panel.html", context)
    return render(request, "inbox/message_detail.html", context)


# --- Reply ---


def _get_workspace_reply(workspace, reply_id):
    return get_object_or_404(
        InboxReply.objects.select_related("inbox_message", "inbox_message__social_account", "author"),
        id=reply_id,
        inbox_message__workspace=workspace,
    )


@login_required
@require_permission("reply_from_inbox")
@require_POST
def send_reply(request, workspace_id, message_id):
    """Send a reply via the platform API and record it."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = ReplyForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid reply.", status=400)

    body = form.cleaned_data["body"]
    account = message.social_account

    # A reply is only recorded if the platform accepted it. Recording it
    # regardless would show the team a sent reply the customer never got.
    try:
        reply = inbox_services.send_reply(message=message, body=body, author=request.user, origin="web_inbox")
    except Exception as exc:
        logger.warning(
            "Reply failed: message_id=%s platform=%s error_type=%s", message.id, account.platform, type(exc).__name__
        )
        response = render(
            request,
            "inbox/partials/_reply_error.html",
            {
                "platform_label": account.get_platform_display(),
                "reason": inbox_services.reply_failure_reason(exc),
            },
        )
        # htmx does not swap on a 4xx/5xx, so the failure is reported as a
        # normal swap plus a header the composer reads to keep the draft text.
        response["HX-Reply-Failed"] = "1"
        return response

    context = {
        "reply": reply,
        "workspace": workspace,
        "message": message,
        **_appended_item_context(message, "reply", reply),
    }
    return render(request, "inbox/partials/_reply_item.html", context)


@login_required
@require_permission("use_inbox")
@require_POST
def save_reply_draft(request, workspace_id, message_id):
    """Save a reply as a draft without sending it."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = ReplyForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid reply.", status=400)

    try:
        inbox_services.create_reply_draft(
            message=message,
            body=form.cleaned_data["body"],
            author=request.user,
        )
    except ValueError as exc:
        return HttpResponse(str(exc), status=400)

    message.refresh_from_db()
    return render(
        request, "inbox/partials/_message_panel.html", _detail_context(workspace, message, actor=request.user)
    )


@login_required
@require_permission("reply_from_inbox")
@require_POST
def send_reply_draft(request, workspace_id, reply_id):
    """Deliver an existing draft reply to the platform."""
    workspace = _get_workspace(request, workspace_id)
    reply = _get_workspace_reply(workspace, reply_id)
    message = reply.inbox_message

    failed = False
    try:
        inbox_services.send_reply_now(reply, actor=request.user, origin="web_inbox")
    except inbox_services.ReplyStateError as exc:
        return HttpResponse(str(exc), status=409)
    except Exception:
        # The draft is kept (now in ``failed`` state) so the team can retry
        # or discard it; the re-rendered panel shows it with failed styling.
        logger.exception("Failed to send draft reply %s", reply.id)
        failed = True

    message.refresh_from_db()
    panel = render(
        request, "inbox/partials/_message_panel.html", _detail_context(workspace, message, actor=request.user)
    )
    if failed:
        panel["HX-Reply-Failed"] = "1"
    return panel


@login_required
@require_permission("use_inbox")
@require_POST
def discard_reply_draft(request, workspace_id, reply_id):
    """Delete a draft (or failed) reply."""
    workspace = _get_workspace(request, workspace_id)
    reply = _get_workspace_reply(workspace, reply_id)
    message = reply.inbox_message

    try:
        inbox_services.discard_reply_draft(reply)
    except inbox_services.ReplyStateError as exc:
        return HttpResponse(str(exc), status=409)

    message.refresh_from_db()
    return render(
        request, "inbox/partials/_message_panel.html", _detail_context(workspace, message, actor=request.user)
    )


# --- Comment Moderation ---


def _moderation_panel(request, workspace, message, action):
    """Run a moderation action and re-render the panel with its outcome."""
    error = ""
    try:
        action()
    except inbox_services.ModerationError as exc:
        error = str(exc)
    message.refresh_from_db()
    context = _detail_context(workspace, message, actor=request.user)
    context["moderation_error"] = error
    return render(request, "inbox/partials/_message_panel.html", context)


@login_required
@require_permission("reply_from_inbox")
@require_POST
def hide_comment(request, workspace_id, message_id):
    """Hide a comment on the platform, or show it again."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)
    hidden = request.POST.get("hidden")
    if hidden not in {"true", "false"}:
        return HttpResponse("Invalid value.", status=400)
    return _moderation_panel(
        request, workspace, message, lambda: inbox_services.set_comment_hidden(message, hidden=hidden == "true")
    )


@login_required
@require_permission("reply_from_inbox")
@require_POST
def delete_comment(request, workspace_id, message_id):
    """Permanently delete a comment from the platform."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)
    return _moderation_panel(
        request, workspace, message, lambda: inbox_services.delete_comment(message, actor=request.user)
    )


# --- Internal Note ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def add_note(request, workspace_id, message_id):
    """Add an internal note to a message."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = InternalNoteForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid note.", status=400)

    note = InternalNote.objects.create(
        inbox_message=message,
        author=request.user,
        body=form.cleaned_data["body"],
    )

    context = {
        "note": note,
        "workspace": workspace,
        "message": message,
        **_appended_item_context(message, "note", note),
    }
    return render(request, "inbox/partials/_note_item.html", context)


# --- Assignment ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def assign_message(request, workspace_id, message_id):
    """Assign a message to a team member."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = AssignForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid assignment.", status=400)

    assigned_to_id = form.cleaned_data.get("assigned_to")
    if assigned_to_id:
        # Verify the user is a workspace member
        membership = (
            WorkspaceMembership.objects.filter(workspace=workspace, user_id=assigned_to_id)
            .select_related("user")
            .first()
        )
        if not membership:
            return HttpResponse("User is not a workspace member.", status=400)
        message.assigned_to = membership.user
    else:
        message.assigned_to = None

    message.save(update_fields=["assigned_to"])
    if message.message_type == InboxMessage.MessageType.DM:
        dm_thread_queryset(message).exclude(pk=message.pk).update(assigned_to=message.assigned_to)

    # Notify the assignee
    if message.assigned_to and message.assigned_to != request.user:
        notify(
            user=message.assigned_to,
            event_type=EventType.NEW_INBOX_MESSAGE,
            title=f"You were assigned a {message.get_message_type_display()}",
            body=f"From {message.sender_name}: {message.body[:100]}",
            data={
                "message_id": str(message.id),
                "workspace_id": str(workspace.id),
            },
        )

    context = _detail_context(workspace, message, actor=request.user)
    return render(request, "inbox/partials/_message_panel.html", context)


# --- Status ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def change_status(request, workspace_id, message_id):
    """Change message status."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = StatusForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid status.", status=400)

    message.status = form.cleaned_data["status"]
    message.save(update_fields=["status"])
    if message.message_type == InboxMessage.MessageType.DM:
        sync_dm_thread_status(message, message.status)

    context = _detail_context(workspace, message, actor=request.user)
    return render(request, "inbox/partials/_message_panel.html", context)


# --- Sentiment Override ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def change_sentiment(request, workspace_id, message_id):
    """Override sentiment manually."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = SentimentForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid sentiment.", status=400)

    message.sentiment = form.cleaned_data["sentiment"]
    message.sentiment_source = InboxMessage.SentimentSource.MANUAL
    message.save(update_fields=["sentiment", "sentiment_source"])

    context = {"message": message, "workspace": workspace}
    return render(request, "inbox/partials/_sentiment_badge.html", context)


# --- Bulk Actions ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def bulk_action(request, workspace_id):
    """Perform bulk actions on multiple messages."""
    workspace = _get_workspace(request, workspace_id)

    form = BulkActionForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid bulk action.", status=400)

    message_ids = form.cleaned_data["message_ids"]
    action = form.cleaned_data["action"]
    value = form.cleaned_data.get("value", "")

    selected = InboxMessage.objects.filter(id__in=message_ids, workspace=workspace)
    # A DM row in the feed stands for its whole conversation.
    qs = InboxMessage.objects.filter(dm_conversation_filter(selected), workspace=workspace)

    if action == "mark_read":
        qs.filter(status=InboxMessage.Status.UNREAD).update(status=InboxMessage.Status.OPEN)
    elif action == "resolve":
        qs.exclude(status=InboxMessage.Status.ARCHIVED).update(status=InboxMessage.Status.RESOLVED)
    elif action == "archive":
        qs.update(status=InboxMessage.Status.ARCHIVED)
    elif action == "assign" and value:
        membership = WorkspaceMembership.objects.filter(workspace=workspace, user_id=value).first()
        if membership:
            qs.update(assigned_to=membership.user)

    # Re-fetch and return updated list
    messages = _feed_page(
        InboxMessage.objects.for_workspace(workspace.id).select_related("social_account", "assigned_to"), workspace
    )

    context = {"workspace": workspace, "inbox_messages": messages}
    return render(request, "inbox/partials/_message_list.html", context)


# --- Saved Replies ---


@login_required
@require_permission("manage_workspace_settings")
def saved_replies_list(request, workspace_id):
    """List saved replies for a workspace."""
    workspace = _get_workspace(request, workspace_id)
    replies = SavedReply.objects.for_workspace(workspace.id)

    context = {"workspace": workspace, "saved_replies": replies}
    return render(request, "inbox/saved_replies.html", context)


@login_required
@require_permission("manage_workspace_settings")
def saved_reply_create(request, workspace_id):
    """Create a new saved reply."""
    workspace = _get_workspace(request, workspace_id)

    if request.method == "POST":
        form = SavedReplyForm(request.POST)
        if form.is_valid():
            reply = form.save(commit=False)
            reply.workspace = workspace
            reply.created_by = request.user
            reply.save()
            return redirect("inbox:saved_replies", workspace_id=workspace.id)
    else:
        form = SavedReplyForm()

    context = {"workspace": workspace, "form": form}

    if request.htmx:
        return render(request, "inbox/partials/_saved_reply_form.html", context)
    return render(request, "inbox/saved_replies.html", context)


@login_required
@require_permission("manage_workspace_settings")
def saved_reply_edit(request, workspace_id, reply_id):
    """Edit an existing saved reply."""
    workspace = _get_workspace(request, workspace_id)
    reply = get_object_or_404(SavedReply, id=reply_id, workspace=workspace)

    if request.method == "POST":
        form = SavedReplyForm(request.POST, instance=reply)
        if form.is_valid():
            form.save()
            return redirect("inbox:saved_replies", workspace_id=workspace.id)
    else:
        form = SavedReplyForm(instance=reply)

    context = {"workspace": workspace, "form": form, "saved_reply": reply}

    if request.htmx:
        return render(request, "inbox/partials/_saved_reply_form.html", context)
    return render(request, "inbox/saved_replies.html", context)


@login_required
@require_permission("manage_workspace_settings")
@require_POST
def saved_reply_delete(request, workspace_id, reply_id):
    """Delete a saved reply."""
    workspace = _get_workspace(request, workspace_id)
    reply = get_object_or_404(SavedReply, id=reply_id, workspace=workspace)
    reply.delete()
    return redirect("inbox:saved_replies", workspace_id=workspace.id)


# --- SLA Config ---


@login_required
@require_permission("manage_workspace_settings")
def sla_config(request, workspace_id):
    """Configure SLA settings for inbox."""
    workspace = _get_workspace(request, workspace_id)
    config, _created = InboxSLAConfig.objects.get_or_create(
        workspace=workspace,
        defaults={"target_response_minutes": 120, "is_active": False},
    )

    if request.method == "POST":
        form = SLAConfigForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            return redirect("inbox:feed", workspace_id=workspace.id)
    else:
        form = SLAConfigForm(instance=config)

    context = {"workspace": workspace, "form": form, "config": config}
    return render(request, "inbox/sla_config.html", context)
