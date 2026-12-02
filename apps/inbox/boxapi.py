"""BoxAPI's Instagram account and inbox endpoints."""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from uuid import UUID

import httpx
from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.social_accounts.models import SocialAccount
from providers.exceptions import MessagingError

PLATFORM = "instagram_boxapi"
BASE_URL = "https://api.sendbox.chat/api/v1"


@dataclass(frozen=True)
class QueuedReply:
    event_id: str


def request_boxapi(method, path, **kwargs):
    if not settings.BOXAPI_API_KEY:
        raise MessagingError("Set the BoxAPI API key before using this connection.", platform=PLATFORM)
    response = httpx.request(
        method,
        BASE_URL + path,
        headers={"X-Api-Key": settings.BOXAPI_API_KEY, "Accept": "application/json"},
        timeout=15,
        follow_redirects=False,
        **kwargs,
    )
    if not response.is_success:
        raise MessagingError(f"BoxAPI rejected the request (HTTP {response.status_code}).", platform=PLATFORM)
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise MessagingError("BoxAPI did not confirm the request.", platform=PLATFORM)
    return payload


def send_response(message, text, recipient):
    account = message.social_account
    if account.needs_reconnect:
        raise MessagingError("Reconnect the Instagram account in BoxAPI.", platform=PLATFORM)
    data = {"account_id": account.account_platform_id, "message": text}
    if message.message_type == "dm" and recipient:
        action = "send_message"
        data["recipient_id"] = recipient
    elif message.message_type == "comment":
        action = "reply_comment"
        data["comment_id"] = message.platform_message_id
    else:
        raise MessagingError("BoxAPI requires a direct-message sender or a comment.", platform=PLATFORM)
    response = request_boxapi("POST", f"/service/actions/{action}", json=data)
    result = response.get("data")
    if isinstance(result, dict):
        event_id = result.get("event_id")
        if result.get("accepted") is True and isinstance(event_id, str) and 0 < len(event_id) <= 255:
            return QueuedReply(event_id)
        reply_id = _reply_id(result)
        if reply_id:
            return reply_id
    raise MessagingError(
        "BoxAPI accepted the request without confirming delivery. Check Instagram or BoxAPI logs before retrying.",
        platform=PLATFORM,
    )


def _reply_id(result):
    reply_id = result.get("message_id") or result.get("comment_id") or result.get("id")
    return str(reply_id) if isinstance(reply_id, (str, int)) and 0 < len(str(reply_id)) <= 255 else ""


def _finish_reply(accounts, event_type, event_id, data):
    from django.db import transaction
    from django.utils import timezone

    from .models import InboxReply
    from .services import _apply_post_send_side_effects

    if not isinstance(event_id, str) or not event_id or len(event_id) > 255:
        return HttpResponse(status=400)
    if not isinstance(data.get("success"), bool):
        return HttpResponse(status=400)
    with transaction.atomic():
        reply = InboxReply.objects.select_for_update().filter(
            boxapi_event_id=event_id, inbox_message__social_account__in=accounts,
        ).first()
        if not reply:
            # The provider can acknowledge delivery before the send transaction commits.
            return HttpResponse(status=503)
        if reply.status != InboxReply.Status.QUEUED:
            return HttpResponse(status=204)
        is_dm = reply.inbox_message.message_type == "dm"
        if (event_type == "action.send_message") != is_dm:
            return HttpResponse(status=400)
        if data["success"] is True:
            result = data.get("result")
            reply.platform_reply_id = _reply_id(result) if isinstance(result, dict) else ""
            reply.sent_at = timezone.now()
            reply.status = InboxReply.Status.SENT
        else:
            reply.status = InboxReply.Status.FAILED
            reply.send_error = "BoxAPI reported that Instagram rejected the reply."
        reply.save(update_fields=["status", "platform_reply_id", "sent_at", "send_error", "updated_at"])
        if reply.status == InboxReply.Status.SENT:
            transaction.on_commit(lambda: _apply_post_send_side_effects(reply.inbox_message), robust=True)
    return HttpResponse(status=204)


def _verified(request):
    secret = settings.BOXAPI_WEBHOOK_SECRET
    stamp = request.headers.get("X-BoxApi-Timestamp", "")
    signature = request.headers.get("X-BoxApi-Signature", "")
    if not secret or not stamp.isascii() or not stamp.isdecimal() or len(stamp) > 12:
        return False
    if abs(time.time() - int(stamp)) > 300 or not signature.isascii():
        return False
    signed_body = stamp.encode("ascii") + b"." + request.body
    digest = hmac.new(secret.encode(), signed_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, "sha256=" + digest)


@csrf_exempt
@require_POST
def webhook(request):
    from .webhooks import _handle_facebook_messaging, _upsert_instagram_comment

    if not _verified(request):
        return HttpResponse(status=401)
    try:
        event = json.loads(request.body)
        if not isinstance(event, dict):
            raise ValueError
    except (UnicodeError, ValueError):
        return HttpResponse(status=400)
    event_type = event.get("event_type")
    reply_events = ("action.send_message", "action.reply_comment")
    if event_type not in ("messaging", "comments", *reply_events):
        return HttpResponse(status=204)
    try:
        account_id = str(UUID(str(event.get("account_id"))))
    except ValueError:
        return HttpResponse(status=400)
    data = event.get("data")
    if not isinstance(data, dict):
        return HttpResponse(status=400)

    accounts = SocialAccount.objects.filter(
        platform=PLATFORM,
        account_platform_id=account_id,
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        workspace__is_archived=False,
    ).select_related("workspace")
    if event_type in reply_events:
        if not accounts.exists():
            return HttpResponse(status=204)
        return _finish_reply(accounts, event_type, event.get("event_id"), data)
    key = "messaging" if event_type == "messaging" else "changes"
    items = data.get(key, [data])
    if not isinstance(items, list):
        return HttpResponse(status=400)
    for account in accounts:
        for item in items:
            if not isinstance(item, dict):
                continue
            if event_type == "messaging":
                if isinstance(item.get("message"), dict) and isinstance(item.get("sender"), dict):
                    _handle_facebook_messaging(account, item)
            else:
                value = item.get("value", item)
                if isinstance(value, dict) and isinstance(value.get("from"), dict):
                    _upsert_instagram_comment(account, value)
    return HttpResponse(status=204)
