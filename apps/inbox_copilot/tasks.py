from datetime import timedelta

from background_task import background
from django.db import transaction
from django.utils import timezone

from apps.inbox.models import InboxMessage

from .models import Profile, Suggestion
from .provider import generate
from .services import can_reply, context, eligible, fingerprint


def blocked(p, now):
    if p.pause and (p.resume_at is None or p.resume_at > now):
        return p.pause
    if p.day == now.date() and p.used >= p.daily_limit:
        return "limit"
    return ""


@transaction.atomic
def discover(p, now):
    p = (
        Profile.objects.select_for_update()
        .defer("secret")
        .filter(pk=p.pk, automatic=True, enabled_at=p.enabled_at)
        .first()
    )
    if not p or not can_reply(p.member) or blocked(p, now):
        return
    comments = (
        InboxMessage.objects.filter(
            workspace_id=p.member.workspace_id,
            social_account__in=p.accounts.all(),
            message_type="comment",
            status__in=["open", "unread"],
            received_at__gte=max(p.enabled_at, now - timedelta(days=1)),
            replies__isnull=True,
        )
        .exclude(sentiment="negative")
        .exclude(pk__in=Suggestion.objects.filter(profile=p).values("message_id"))
        .select_related("social_account")
        .order_by("received_at")
    )
    for message in comments[:10]:
        ok = eligible(p, message)
        Suggestion.objects.get_or_create(
            profile=p,
            message=message,
            defaults={"state": "queued" if ok else "dismissed", "fingerprint": fingerprint(message)},
        )
        if ok:
            break


@transaction.atomic
def claim(pk, profile_id):
    p = Profile.objects.select_for_update().filter(pk=profile_id).first()
    if not p:
        return None
    item = Suggestion.objects.select_for_update().filter(pk=pk, profile=p, state="queued").first()
    if not item:
        return None
    now = timezone.now()
    if not eligible(p, item.message) or item.fingerprint != fingerprint(item.message):
        item.state = "dismissed"
    else:
        item.state = blocked(p, now) or "working"
    item.save(update_fields=["state", "changed"])
    if item.state != "working":
        return None
    p.used = p.used + 1 if p.day == now.date() else 1
    p.day = now.date()
    p.save(update_fields=["used", "day"])
    return item, p


def process(pk, profile_id):
    job = claim(pk, profile_id)
    if not job:
        return
    item, p = job
    state, body = generate(p.secret, context(p, item.message))
    now = timezone.now()
    with transaction.atomic():
        current = Profile.objects.select_for_update().filter(pk=p.pk, enabled_at=p.enabled_at).first()
        if not current:
            return
        if state in ("credentials", "quota", "throttled", "error"):
            current.pause = state
            current.resume_at = now + timedelta(minutes=10) if state in ("throttled", "error") else None
            current.save(update_fields=["pause", "resume_at"])
        message = InboxMessage.objects.filter(pk=item.message_id).first()
        if not message or not eligible(current, message) or fingerprint(message) != item.fingerprint:
            state, body = "dismissed", ""
        Suggestion.objects.filter(pk=pk, state="working", changed=item.changed).update(
            state=state, body=body, changed=now
        )


@background(schedule=0)
def process_copilot():
    now = timezone.now()
    Suggestion.objects.filter(changed__lt=now - timedelta(days=14)).delete()
    Suggestion.objects.filter(state="working", changed__lt=now - timedelta(minutes=3)).update(state="error")
    for p in Profile.objects.only("id", "enabled_at").filter(automatic=True):
        discover(p, now)
    # Bound each run to one provider request on the general worker.
    for pk, profile_id in (
        Suggestion.objects.filter(state="queued").order_by("changed").values_list("pk", "profile_id")[:1]
    ):
        process(pk, profile_id)
