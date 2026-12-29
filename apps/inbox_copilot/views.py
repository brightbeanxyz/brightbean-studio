from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from apps.inbox.models import InboxMessage
from apps.members.decorators import require_permission
from apps.social_accounts.models import SocialAccount

from .models import Profile, Suggestion
from .services import can_reply, eligible, fingerprint
from .tasks import blocked


def membership(request, workspace_id):
    member = getattr(request, "workspace_membership", None)
    if not member or member.user_id != request.user.pk or str(member.workspace_id) != str(workspace_id):
        raise PermissionDenied
    return member


class Preferences(forms.Form):
    key = forms.CharField(
        label="OpenAI API key",
        max_length=512,
        required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password", "class": "w-full"}),
    )
    accounts = forms.ModelMultipleChoiceField(
        queryset=SocialAccount.objects.none(),
        widget=forms.CheckboxSelectMultiple,
    )
    instructions = forms.CharField(
        label="Voice notes",
        max_length=400,
        required=False,
        widget=forms.Textarea(
            attrs={"rows": 3, "class": "w-full", "placeholder": "Short, warm replies. Skip hashtags."}
        ),
    )
    daily_limit = forms.IntegerField(label="Daily request limit (UTC)", min_value=1, max_value=100, initial=10)
    automatic = forms.BooleanField(label="Prepare drafts for new comments automatically", required=False)

    def clean_key(self):
        key = self.cleaned_data["key"]
        if key and (not key.startswith("sk-") or not key.isascii() or not key.isprintable() or " " in key):
            raise forms.ValidationError("Enter a valid OpenAI API key.")
        return key


@sensitive_post_parameters("key")
@sensitive_variables()
@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def preferences(request, workspace_id):
    member = membership(request, workspace_id)
    profiles = Profile.objects.filter(member=member).defer("secret")
    if request.method == "POST" and request.POST.get("action") == "remove":
        profiles.delete()
        return redirect("inbox:feed", workspace_id=workspace_id)
    if not can_reply(member):
        raise PermissionDenied
    p = profiles.select_for_update().first()
    initial = {}
    if p:
        initial = dict(
            accounts=p.accounts.all(), instructions=p.instructions, daily_limit=p.daily_limit, automatic=p.automatic
        )
    form = Preferences(request.POST if request.method == "POST" else None, initial=initial)
    form.fields["key"].required = not p
    form.fields["accounts"].queryset = SocialAccount.objects.for_workspace(member.workspace_id)
    if form.is_valid():
        data = form.cleaned_data
        if p is None:
            p = Profile(member=member)
        if data["key"]:
            p.secret = data["key"]
        p.instructions = data["instructions"]
        p.daily_limit = data["daily_limit"]
        p.automatic = data["automatic"]
        p.enabled_at = timezone.now()
        p.pause = ""
        p.resume_at = None
        p.save()
        p.accounts.set(data["accounts"])
        Suggestion.objects.filter(profile=p).delete()
        return redirect("inbox:copilot_settings", workspace_id=workspace_id)
    return render(
        request,
        "inbox_copilot/settings.html",
        {
            "workspace": member.workspace,
            "form": form,
            "connected": bool(p),
            "status": blocked(p, timezone.now()) if p else "",
        },
    )


@login_required
@never_cache
@require_permission("reply_from_inbox")
@require_POST
@transaction.atomic
def suggestion(request, workspace_id, message_id):
    member = membership(request, workspace_id)
    if not can_reply(member):
        raise PermissionDenied
    p = Profile.objects.select_for_update().defer("secret").filter(member=member).first()
    if not p:
        return JsonResponse({"state": "off"})
    message = get_object_or_404(InboxMessage, workspace_id=member.workspace_id, pk=message_id)
    if not eligible(p, message):
        return JsonResponse({"state": "off"})
    action = request.POST.get("action", "read")
    items = Suggestion.objects.filter(profile=p, message=message)
    digest = fingerprint(message)
    if action == "draft":
        reason = blocked(p, timezone.now())
        if reason:
            return JsonResponse({"state": reason})
        if not items.filter(state__in=["queued", "working"]).exists():
            Suggestion.objects.update_or_create(
                profile=p, message=message, defaults={"state": "queued", "body": "", "fingerprint": digest}
            )
    elif action == "dismiss":
        Suggestion.objects.update_or_create(
            profile=p, message=message, defaults={"state": "dismissed", "body": "", "fingerprint": digest}
        )
    elif action != "read":
        return JsonResponse({}, status=400)
    item = items.first()
    if not item:
        return JsonResponse({"state": blocked(p, timezone.now()) or "idle"})
    state = item.state if item.fingerprint == digest else "stale"
    return JsonResponse({"state": state, "body": item.body if state == "ready" else ""})
