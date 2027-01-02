"""Service layer for the Unified Social Inbox (F-3.1).

Both the HTMX views and the programmatic surfaces (the ``/api/v1/inbox``
REST router and the MCP inbox tools) go through these functions so the
three can't drift — the same rule the composer follows with
``apps.composer.services``.

A reply now has a lifecycle: it is created as a ``draft``, then a separate
send step delivers it to the platform and moves it to ``sent`` (or
``failed`` if the platform refused it). The platform-dispatch logic used
to live in ``apps/inbox/views.py``; it moved here verbatim.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.analytics.services import platform_name
from providers import PROVIDER_REGISTRY, get_provider
from providers.base import SocialProvider
from providers.exceptions import MessagingError
from providers.meta_messaging import META_DM_PLATFORMS

from .conversations import dm_thread_queryset
from .models import InboxMessage, InboxReply, InboxSLAConfig
from .reply_policy import PROGRAMMATIC, recipient_id, reply_eligibility

logger = logging.getLogger(__name__)

# Message types answered on a comment edge rather than a messaging endpoint.
_COMMENT_LIKE_TYPES = {
    InboxMessage.MessageType.COMMENT,
    InboxMessage.MessageType.MENTION,
    InboxMessage.MessageType.REVIEW,
}

# States a reply can be sent (or re-sent) from.
_SENDABLE_STATUSES = {InboxReply.Status.DRAFT, InboxReply.Status.FAILED}


class ReplyStateError(ValueError):
    """Raised when an operation is not valid for a reply's current status."""


class ModerationError(Exception):
    """A comment could not be moderated. The text is safe to show to the user."""


# ---------------------------------------------------------------------------
# Platform dispatch (moved from views.py, behaviour unchanged)
# ---------------------------------------------------------------------------


def reply_failure_reason(exc: Exception) -> str:
    """A short, actionable reason for the user.

    The platform's own error text carries internal diagnostics (trace IDs,
    raw API JSON) that mean nothing to a workspace member, so it stays in
    the log and the UI/API gets a stable sentence instead.
    """
    import httpx

    from providers.exceptions import OAuthError, RateLimitError, TokenExpiredError

    if isinstance(exc, MessagingError):
        return str(exc)
    if isinstance(exc, httpx.TransportError):
        return "Delivery could not be confirmed. Check the conversation before retrying."
    if isinstance(exc, RateLimitError):
        return "the account has hit its rate limit. Wait a few minutes and try again."
    if isinstance(exc, TokenExpiredError | OAuthError):
        return "the connection has expired. Reconnect the account in Workspace Settings."
    return "the platform rejected it. Try again, or reconnect the account if this keeps happening."


def _dispatch_to_platform(message: InboxMessage, body: str, *, origin=PROGRAMMATIC, actor=None) -> str:
    """Post ``body`` back to the platform and return the platform's reply ID.

    Raises if the platform refuses it, so the caller can avoid recording a
    reply as delivered when it never was.
    """
    from apps.common import quota
    from apps.publisher.engine import _resolve_publish_credentials

    account = message.social_account
    credentials = _resolve_publish_credentials(account)
    provider = get_provider(account.platform, credentials)

    # The messaging endpoints address a person, not a message, so carry the
    # sender's platform-scoped ID alongside the original payload.
    extra = dict(message.extra or {})
    recipient = recipient_id(message)
    if recipient:
        extra.setdefault("recipient_id", recipient)

    if message.message_type in _COMMENT_LIKE_TYPES:
        if (message.extra or {}).get("comment_deleted_at"):
            raise MessagingError("This comment was deleted from the platform.", platform=account.platform)
        with quota.booked_spend(account.platform, provider, "reply"):
            result = provider.reply_to_comment(
                access_token=account.oauth_access_token,
                comment_id=message.platform_message_id,
                text=body,
                extra=extra,
            )
    else:
        policy = reply_eligibility(message, origin=origin, actor=actor, credentials=credentials)
        if not policy["can_send"]:
            raise MessagingError(policy["reason"], platform=account.platform)
        result = provider.reply_to_message(
            access_token=account.oauth_access_token,
            message_id=message.platform_message_id,
            text=body,
            extra=extra,
            human_agent=policy["human_agent"],
        )

    if message.message_type == "dm" and account.platform in META_DM_PLATFORMS and not result.platform_message_id:
        raise MessagingError(
            "Delivery could not be confirmed. Check the conversation before retrying.", platform=account.platform
        )
    return result.platform_message_id


def _apply_post_send_side_effects(message: InboxMessage, *, sent_at=None) -> None:
    """Resolve or open the message after a reply goes out, per SLA config.

    A DM reply answers its conversation up to the moment it was sent, so the
    status applies to every DM from the customer received by then, whichever
    row the reply hangs on. Later messages stay as they are: nobody has
    answered them yet.
    """
    rows = InboxMessage.objects.filter(pk=message.pk)
    if message.message_type == InboxMessage.MessageType.DM:
        rows = dm_thread_queryset(message).filter(Q(pk=message.pk) | Q(received_at__lte=sent_at or timezone.now()))
    sla_config = InboxSLAConfig.objects.filter(workspace=message.workspace, is_active=True).first()
    if sla_config and sla_config.auto_resolve_on_reply:
        rows.exclude(status=InboxMessage.Status.RESOLVED).update(status=InboxMessage.Status.RESOLVED)
        message.status = InboxMessage.Status.RESOLVED
    else:
        rows.filter(status=InboxMessage.Status.UNREAD).update(status=InboxMessage.Status.OPEN)
        if message.status == InboxMessage.Status.UNREAD:
            message.status = InboxMessage.Status.OPEN


# ---------------------------------------------------------------------------
# Draft lifecycle
# ---------------------------------------------------------------------------


def create_reply_draft(*, message: InboxMessage, body: str, author=None) -> InboxReply:
    """Create a ``draft`` reply against ``message``. Not sent anywhere."""
    body = (body or "").strip()
    if not body:
        raise ValueError("Reply body cannot be empty.")
    return InboxReply.objects.create(
        inbox_message=message,
        author=author,
        body=body,
        status=InboxReply.Status.DRAFT,
    )


def _lock_reply(reply: InboxReply) -> None:
    """Refresh the caller's instance while locking the row for this transaction."""
    try:
        reply.refresh_from_db(from_queryset=InboxReply.objects.select_for_update())
    except InboxReply.DoesNotExist as exc:
        raise ReplyStateError("This reply has been discarded.") from exc


@transaction.atomic
def update_reply_draft(reply: InboxReply, *, body: str) -> InboxReply:
    """Edit a draft (or failed) reply's body."""
    _lock_reply(reply)
    if reply.status not in _SENDABLE_STATUSES:
        raise ReplyStateError(f"A {reply.get_status_display().lower()} reply cannot be edited.")
    body = (body or "").strip()
    if not body:
        raise ValueError("Reply body cannot be empty.")
    reply.body = body
    reply.save(update_fields=["body", "updated_at"])
    return reply


@transaction.atomic
def discard_reply_draft(reply: InboxReply) -> None:
    """Delete a draft (or failed) reply. Sent replies are permanent."""
    _lock_reply(reply)
    if reply.status not in _SENDABLE_STATUSES:
        raise ReplyStateError(f"A {reply.get_status_display().lower()} reply cannot be discarded.")
    reply.delete()


def send_reply_now(reply: InboxReply, *, actor=None, origin=PROGRAMMATIC) -> InboxReply:
    """Deliver an existing draft/failed reply to the platform.

    On a platform refusal the row is kept and moved to ``failed`` with a
    human-readable ``send_error`` so the team can retry; the underlying
    exception is re-raised for the caller to shape into its own error.
    Providers without a reply API retain the historical local-record behavior,
    except Meta DMs: those must be confirmed by the platform before becoming sent.
    """
    failure = None
    with transaction.atomic():
        # Keep the lock through delivery and persistence. Every competing send,
        # edit or discard must check the latest state after acquiring this lock.
        _lock_reply(reply)
        if reply.status not in _SENDABLE_STATUSES:
            raise ReplyStateError(f"A {reply.get_status_display().lower()} reply cannot be sent again.")

        message = reply.inbox_message
        if actor is not None and reply.author_id is None:
            reply.author = actor

        try:
            platform_reply_id = _dispatch_to_platform(message, reply.body, origin=origin, actor=actor)
        except Exception as exc:
            if isinstance(exc, NotImplementedError) and not (
                message.message_type == "dm" and message.social_account.platform in META_DM_PLATFORMS
            ):
                platform_reply_id = ""
            else:
                if isinstance(exc, NotImplementedError):
                    exc = MessagingError(
                        "This connection cannot send DMs. Reconnect the account or check its configuration."
                    )
                logger.warning(
                    "Inbox reply failed: reply_id=%s platform=%s error_type=%s",
                    reply.id,
                    message.social_account.platform,
                    type(exc).__name__,
                )
                reply.status = InboxReply.Status.FAILED
                reply.send_error = reply_failure_reason(exc)
                reply.save(update_fields=["status", "send_error", "author", "updated_at"])
                failure = exc

        if failure is None:
            reply.status = InboxReply.Status.SENT
            reply.platform_reply_id = platform_reply_id
            reply.send_error = ""
            reply.sent_at = timezone.now()
            reply.save(update_fields=["status", "platform_reply_id", "send_error", "sent_at", "author", "updated_at"])

    # Raising inside atomic would roll back the failed status and its reason.
    if failure is not None:
        raise failure
    # SLA bookkeeping must not roll back a reply already delivered externally.
    try:
        _apply_post_send_side_effects(message, sent_at=reply.sent_at)
    except Exception:
        logger.exception("Inbox reply %s was sent, but updating the message status failed", reply.id)
    return reply


def send_reply(*, message: InboxMessage, body: str, author=None, origin=PROGRAMMATIC) -> InboxReply:
    """Create a reply and send it in one step (the classic composer flow).

    Refused Meta DM replies are retained as failed drafts for human review.
    Other providers retain their existing failed-row cleanup behavior.
    """
    with transaction.atomic():
        reply = create_reply_draft(message=message, body=body, author=author)
    try:
        return send_reply_now(reply, actor=author, origin=origin)
    except Exception:
        if not (message.message_type == "dm" and message.social_account.platform in META_DM_PLATFORMS):
            InboxReply.objects.filter(pk=reply.pk, status=InboxReply.Status.FAILED).delete()
        raise


# ---------------------------------------------------------------------------
# Comment moderation
# ---------------------------------------------------------------------------


def _can_moderate(message: InboxMessage, method: str) -> bool:
    """Whether ``message`` is a live comment whose provider implements ``method``.

    A platform opts in by overriding the method, so adding one needs no change
    here. Mentions are excluded on purpose: they live on somebody else's post,
    and a caption mention carries a *media* id, not a comment id.
    """
    provider_cls = PROVIDER_REGISTRY.get(message.social_account.platform)
    return (
        message.message_type == InboxMessage.MessageType.COMMENT
        and provider_cls is not None
        and getattr(provider_cls, method) is not getattr(SocialProvider, method)
        and not (message.extra or {}).get("comment_deleted_at")
    )


def can_hide_comment(message: InboxMessage) -> bool:
    return _can_moderate(message, "set_comment_hidden")


def can_delete_comment(message: InboxMessage) -> bool:
    return _can_moderate(message, "delete_comment")


def _moderation_failure_reason(exc: Exception, platform: str) -> str:
    import httpx

    from providers.exceptions import APIError, OAuthError, RateLimitError, TokenExpiredError

    if isinstance(exc, RateLimitError):
        return "The account has hit its rate limit. Wait a few minutes and try again."
    if isinstance(exc, TokenExpiredError | OAuthError):
        return "The connection has expired. Reconnect the account in Workspace Settings."
    status_code = getattr(exc, "status_code", None)
    # An APIError without a status means no answer we can trust came back, unless
    # it is marked permanent, which is how a call we refused to send reports itself.
    unconfirmed = isinstance(exc, APIError) and status_code is None and exc.retryable
    if isinstance(exc, httpx.TransportError) or unconfirmed or (status_code is not None and status_code >= 500):
        return f"{platform} did not confirm the change. Check the comment on {platform} before trying again."
    return f"{platform} refused the change. The comment may already be gone, or the account may need to be reconnected."


def _moderate_comment(message: InboxMessage, action: str, *, allowed, call, apply) -> InboxMessage:
    """Run ``call`` against the platform, then ``apply`` the confirmed result.

    The row stays locked through both steps, so two people acting on the same
    comment are served one after the other and the second sees the first's result.
    """
    from apps.publisher.engine import _resolve_publish_credentials

    with transaction.atomic():
        message = (
            InboxMessage.objects.select_for_update(of=("self",)).select_related("social_account").get(pk=message.pk)
        )
        if not allowed(message):
            raise ModerationError("This comment can no longer be changed from the inbox.")
        account = message.social_account
        try:
            provider = get_provider(account.platform, _resolve_publish_credentials(account))
            call(provider, account.oauth_access_token, message.platform_message_id)
        except Exception as exc:
            logger.warning(
                "Comment moderation failed: action=%s message_id=%s platform=%s error_type=%s status=%s",
                action,
                message.id,
                account.platform,
                type(exc).__name__,
                getattr(exc, "status_code", None),
            )
            raise ModerationError(_moderation_failure_reason(exc, platform_name(account))) from exc
        apply(message)
    logger.info("Comment moderated: action=%s message_id=%s platform=%s", action, message.id, account.platform)
    return message


def set_comment_hidden(message: InboxMessage, *, hidden: bool) -> InboxMessage:
    """Hide a comment from the public, or show it again."""

    def call(provider, token, comment_id):
        provider.set_comment_hidden(token, comment_id, hidden)

    def apply(row):
        row.extra = {**(row.extra or {}), "comment_hidden": hidden}
        row.save(update_fields=["extra"])

    action = "hide" if hidden else "unhide"
    return _moderate_comment(message, action, allowed=can_hide_comment, call=call, apply=apply)


def delete_comment(message: InboxMessage, *, actor=None) -> InboxMessage:
    """Permanently delete a comment on the platform and archive it here.

    The inbox row is kept, with who deleted it and when: the platform copy is
    gone for good, so this is the only record left of what was removed.
    """

    def call(provider, token, comment_id):
        provider.delete_comment(token, comment_id)

    def apply(row):
        row.extra = {
            **(row.extra or {}),
            "comment_deleted_at": timezone.now().isoformat(),
            "comment_deleted_by": str(actor.pk) if actor is not None else "",
        }
        row.status = InboxMessage.Status.ARCHIVED
        row.save(update_fields=["extra", "status"])

    return _moderate_comment(message, "delete", allowed=can_delete_comment, call=call, apply=apply)
