from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.utils import filter_users_by_email
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.utils import build_absolute_uri
from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse

from apps.accounts.models import OAuthConnection, User
from apps.accounts.signup_links import custom_signup_url, mark_invite_lapsed, pending_invite_email, signup_allowed
from apps.common.mail import transactional


def _signup_refused_response(request):
    """What someone who may not sign up gets: ``CUSTOM_SIGNUP_URL``, else the closed notice."""
    custom = custom_signup_url(request)
    if custom:
        return redirect(custom)
    return render(request, "account/signup_closed.html")


def _is_oidc(sociallogin):
    # The provider type, not our provider_id: apps added in the Django admin
    # must not slip past the restrictions.
    provider = sociallogin.provider
    return provider is not None and provider.id == "openid_connect"


def _claim_matches(claim, expected):
    """Whether a claim equals ``expected``, or contains it (list, or object keyed by role)."""
    if isinstance(claim, dict):
        return claim.get(expected) not in (None, False)
    if isinstance(claim, list):
        return expected in claim
    if isinstance(claim, bool):
        claim = str(claim).lower()
    return claim == expected


def _oidc_refusal(sociallogin):
    """Why this identity may not sign in (``OIDC_*`` restrictions), or None."""
    data = sociallogin.account.extra_data
    userinfo = data.get("userinfo") or {}
    id_token = data.get("id_token") or {}
    # OpenID Connect Core 5.3.2: userinfo about another subject must not be used.
    if userinfo and id_token and userinfo.get("sub") != id_token.get("sub"):
        return "The identity provider returned inconsistent user information."

    if settings.OIDC_ALLOWED_DOMAINS:
        domains = {e.email.rpartition("@")[2].lower() for e in sociallogin.email_addresses if e.verified}
        if not domains & set(settings.OIDC_ALLOWED_DOMAINS):
            return "Your account needs a verified email address from an allowed domain."

    if settings.OIDC_REQUIRED_CLAIM:
        claims = {**id_token, **userinfo}
        if not _claim_matches(claims.get(settings.OIDC_REQUIRED_CLAIM), settings.OIDC_REQUIRED_CLAIM_VALUE):
            return "Your account does not have access to this application."
    return None


def _oidc_account_exists(request, sociallogin):
    """Tell the owner of a verified address how to connect an account that is not linked."""
    if sociallogin.is_existing or sociallogin.state.get("process") == "connect":
        return None
    for address in sociallogin.email_addresses:
        if address.verified and User.objects.filter(email__iexact=address.email).exists():
            return (
                "An account with this email address already exists. Log in to it another way, "
                f"then connect your sign-in at {reverse('socialaccount_connections')}."
            )
    return None


def create_account_under_invitation(request, save, *, invite_required=False):
    """Run ``save()``, which creates the account, as the single use of the visitor's invite.

    In invite mode the gate (``is_open_for_signup``) only *reads* the invitation,
    so two overlapping signups carrying the same token would both pass it before
    either accepted the invite — one link, two accounts. Here the invitation row
    is locked for the transaction that creates the account and accepted inside
    it: a second request waits on the lock, then finds the invite used, and its
    account is rolled back. ``apps.accounts.signals`` then only moves the new
    user out of their auto-provisioned org.

    Re-entrant, because a social signup through the form saves via both adapters.
    """
    if not (settings.SIGNUP_MODE == "invite" or invite_required) or getattr(
        request, "_creating_invited_account", False
    ):
        return save()

    from apps.members.models import Invitation
    from apps.members.services import accept_invitation

    token = request.session.get("pending_invite_token")
    with transaction.atomic():
        invitation = (
            Invitation.objects.select_for_update().filter(token=token, accepted_at__isnull=True).first()
            if token
            else None
        )
        if invitation is None or invitation.is_expired:
            mark_invite_lapsed(request)
            raise ImmediateHttpResponse(_signup_refused_response(request))
        request._creating_invited_account = True
        try:
            user = save()
        finally:
            request._creating_invited_account = False
        # Skip the email-match check: the session token is proof of delivery,
        # and social logins return a provider-controlled email that often
        # differs from the invited address.
        accept_invitation(invitation, user, require_email_match=False)
    return user


class AccountAdapter(DefaultAccountAdapter):
    """Marks allauth's own mail as transactional and applies ``SIGNUP_MODE``.

    Password resets, email confirmations and login codes are mail a person is
    sitting in front of waiting for. Without this they would carry the default
    ``notification`` class and be subject to the per-recipient cap in
    ``apps.common.mail`` — so a user who had already received their allowance of
    publish-failure notices that hour could not reset their own password. The
    global daily cap still applies; nothing bypasses that.

    ``render_mail`` is the single seam every allauth email passes through, so
    overriding it here covers all of them without touching a template. It also
    points any ``signup_url`` in the context (the unknown-account email sent on
    a password reset for an address with no account) at ``CUSTOM_SIGNUP_URL``.

    ``is_open_for_signup`` gates both doors: the email form, and social signups,
    because ``DefaultSocialAccountAdapter.is_open_for_signup`` delegates here.
    That matters since ``SOCIALACCOUNT_AUTO_SIGNUP`` creates the account during
    the provider callback, without the signup page ever rendering. Someone who
    may not sign up is redirected to ``CUSTOM_SIGNUP_URL`` when it is set, and
    otherwise shown ``account/signup_closed.html``; allauth handles the
    ``ImmediateHttpResponse`` on the signup page and the provider callback.
    ``save_user`` makes the invite that allowed an invite-mode signup single-use
    (``create_account_under_invitation``).
    """

    def is_open_for_signup(self, request):
        if signup_allowed(request):
            return True
        custom = custom_signup_url(request)
        if custom:
            raise ImmediateHttpResponse(redirect(custom))
        return False

    def save_user(self, request, user, form, commit=True):
        if not commit:
            return super().save_user(request, user, form, commit=False)
        return create_account_under_invitation(
            request, lambda: super(AccountAdapter, self).save_user(request, user, form)
        )

    def render_mail(self, template_prefix, email, context, headers=None):
        if "signup_url" in context:
            request = context.get("request")
            custom = custom_signup_url(request)
            if custom:
                context = {**context, "signup_url": build_absolute_uri(request, custom)}
        return super().render_mail(
            template_prefix,
            email,
            context,
            headers={**(headers or {}), **transactional()},
        )


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    """Applies the OIDC restrictions and syncs Google social logins to OAuthConnection."""

    def can_authenticate_by_email(self, login, email):
        """OIDC links ordinary accounts by their primary address, and only when enabled."""
        if not _is_oidc(login):
            return super().can_authenticate_by_email(login, email)
        # Each OIDC app has to ask for it.
        if login.provider.app.settings.get("email_authentication") is not True:
            return False
        return all(
            user.email.lower() == email.lower() and not (user.is_staff or user.is_superuser)
            for user in filter_users_by_email(email)
        )

    def is_open_for_signup(self, request, sociallogin):
        if not super().is_open_for_signup(request, sociallogin):
            return False
        if _is_oidc(sociallogin) and not settings.OIDC_AUTO_PROVISION:
            return pending_invite_email(request) is not None
        return True

    def populate_user(self, request, sociallogin, data):
        """Set user.name from the provider profile (custom User model has 'name', not first/last)."""
        user = super().populate_user(request, sociallogin, data)
        first_name = data.get("first_name") or ""
        last_name = data.get("last_name") or ""
        full_name = f"{first_name} {last_name}".strip() or (data.get("name") or "").strip()
        if full_name and not user.name:
            user.name = full_name
        return user

    def save_user(self, request, sociallogin, form=None):
        """Create OAuthConnection after saving a new social signup."""
        user = create_account_under_invitation(
            request,
            lambda: super(SocialAccountAdapter, self).save_user(request, sociallogin, form),
            invite_required=_is_oidc(sociallogin) and not settings.OIDC_AUTO_PROVISION,
        )
        self._sync_oauth_connection(user, sociallogin)
        return user

    def pre_social_login(self, request, sociallogin):
        """Enforce the OIDC restrictions, then sync OAuthConnection for returning users.

        Runs after the provider answered and before anyone is logged in, linked
        or signed up, for new and existing accounts alike.
        """
        super().pre_social_login(request, sociallogin)
        if _is_oidc(sociallogin):
            refusal = _oidc_refusal(sociallogin) or _oidc_account_exists(request, sociallogin)
            if refusal:
                messages.error(request, refusal)
                raise ImmediateHttpResponse(redirect("account_login"))
        if sociallogin.is_existing:
            self._sync_oauth_connection(sociallogin.user, sociallogin)

    def _sync_oauth_connection(self, user, sociallogin):
        account = sociallogin.account
        if account.provider != "google":
            return
        provider_email = ""
        for ea in sociallogin.email_addresses:
            provider_email = ea.email
            break
        OAuthConnection.objects.update_or_create(
            provider=OAuthConnection.Provider.GOOGLE,
            provider_user_id=account.uid,
            defaults={"user": user, "provider_email": provider_email},
        )
