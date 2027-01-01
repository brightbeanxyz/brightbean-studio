"""Connecting Reddit, which is reached through Composio (see providers/reddit.py).

Three steps, each its own view:

1. ``connect_reddit``: explain what is about to happen, then ask Composio for
   a Connect Link and send the person to it.
2. ``reddit_callback``: Composio sends them back here once Reddit has been
   approved. The connection is looked up from what *we* stored when the link
   was made, never from the query string.
3. ``select_subreddit``: a Reddit login is a person, but an account here is
   one subreddit, so they pick which to post to.
"""

import logging
import secrets
from urllib.parse import urlencode

from csp.decorators import csp_update
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET
from django_ratelimit.decorators import ratelimit

from apps.credentials.models import PlatformCredential
from apps.members.decorators import require_permission
from providers.exceptions import ProviderError
from providers.reddit import clean_subreddit_name, composio_user_id, connection_token, split_connection_token

from .models import SocialAccount
from .provider_factory import _get_provider_for_platform

logger = logging.getLogger(__name__)

REDDIT = PlatformCredential.Platform.REDDIT
# A link being followed: which connection we asked Composio to make.
REDDIT_LINK_SESSION_KEY = "reddit_connect_link"
# An approved connection waiting for its subreddits to be chosen.
REDDIT_SELECT_SESSION_KEY = "reddit_connect_select"

_NOT_CONFIGURED = "Reddit is not configured. Please contact your administrator."

# The connect form posts to us and we answer with a redirect to the Connect
# Link (connect.composio.dev, which redirects on to dashboard.composio.dev).
# Browsers hold every redirect that follows a form to the page's form-action
# policy, so without this the button does nothing at all, and only where the
# policy is enforced: development and tests merely report violations.
_COMPOSIO_FORM_ACTION = "https://composio.dev https://*.composio.dev"


def _is_configured(request) -> bool:
    from .views import _get_configured_platforms

    return REDDIT in _get_configured_platforms(request.org.id)


@csp_update(FORM_ACTION=_COMPOSIO_FORM_ACTION)
@login_required
@require_permission("manage_social_accounts")
@ratelimit(key="user", rate="20/m", method="POST", block=True)
def connect_reddit(request, workspace_id):
    """GET: say what happens next. POST: start a Composio Connect Link."""
    from .views import _sign_state

    if not _is_configured(request):
        messages.error(request, _NOT_CONFIGURED)
        return redirect("social_accounts:connect", workspace_id=workspace_id)

    if request.method != "POST":
        return render(request, "social_accounts/reddit_connect.html", {"workspace_id": workspace_id})

    nonce = secrets.token_urlsafe(32)
    state = _sign_state(workspace_id, REDDIT, request.user.id, nonce)
    callback_url = request.build_absolute_uri(reverse("social_accounts:reddit_callback"))
    try:
        provider = _get_provider_for_platform(REDDIT, request.org.id)
        redirect_url, connected_account_id = provider.start_connection(
            composio_user_id(workspace_id), f"{callback_url}?{urlencode({'state': state})}"
        )
    except ProviderError:
        logger.exception("Could not start a Reddit connection")
        messages.error(request, "Could not start the Reddit connection. Please try again.")
        return render(request, "social_accounts/reddit_connect.html", {"workspace_id": workspace_id})

    request.session[REDDIT_LINK_SESSION_KEY] = {
        "nonce": nonce,
        "workspace_id": str(workspace_id),
        "connected_account_id": connected_account_id,
    }
    return redirect(redirect_url)


@login_required
@ratelimit(key="user", rate="20/m", block=True)
@require_GET
def reddit_callback(request):
    """Where Composio returns the person after they approve (or refuse) on Reddit."""
    from apps.members.models import WorkspaceMembership

    from .views import _unsign_state

    session_data = request.session.pop(REDDIT_LINK_SESSION_KEY, {})
    try:
        state = _unsign_state(request.GET.get("state", ""))
    except signing.BadSignature:
        messages.error(request, "Invalid or expired Reddit connection. Please try again.")
        return redirect("dashboard")
    if (
        not session_data
        or session_data.get("nonce") != state.get("nonce")
        or session_data.get("workspace_id") != state.get("workspace_id")
        or state.get("platform") != REDDIT
    ):
        messages.error(request, "Reddit connection mismatch. Please try again.")
        return redirect("dashboard")
    if str(request.user.id) != state.get("user_id"):
        raise PermissionDenied("Reddit connection does not match current user.")

    workspace_id = state["workspace_id"]
    # Re-check workspace membership - the user may have lost access meanwhile.
    membership = WorkspaceMembership.objects.filter(user=request.user, workspace_id=workspace_id).first()
    if not membership:
        raise PermissionDenied("You no longer have access to this workspace.")
    if not membership.effective_permissions.get("manage_social_accounts", False):
        raise PermissionDenied("You no longer have permission to manage social accounts.")

    # The id comes from our session, not from Composio's query string: a
    # callback URL is something anyone can type, and a connection id in it
    # would let one workspace attach another's Reddit login.
    connected_account_id = session_data["connected_account_id"]
    try:
        provider = _get_provider_for_platform(REDDIT, request.org.id)
        if provider.connection_status(connected_account_id) != "ACTIVE":
            messages.error(request, "Reddit was not connected: the request was cancelled or it expired.")
            return redirect("social_accounts:connect", workspace_id=workspace_id)
        username = provider.reddit_username(connected_account_id)
        token = connection_token(connected_account_id, username)
        subreddits = provider.moderated_subreddits(token)
    except ProviderError:
        logger.exception("Reddit connection could not be completed")
        messages.error(request, "Failed to connect Reddit. Please try again.")
        return redirect("social_accounts:connect", workspace_id=workspace_id)

    request.session[REDDIT_SELECT_SESSION_KEY] = {
        "workspace_id": workspace_id,
        "token": token,
        "subreddits": subreddits,
    }
    return redirect("social_accounts:select_subreddit", workspace_id=workspace_id)


@login_required
@require_permission("manage_social_accounts")
@ratelimit(key="user", rate="20/m", method="POST", block=True)
def select_subreddit(request, workspace_id):
    """Choose which subreddits the approved Reddit login posts to."""
    from .views import _create_or_update_account

    data = request.session.get(REDDIT_SELECT_SESSION_KEY)
    if not data or data.get("workspace_id") != str(workspace_id):
        messages.error(request, "No Reddit connection in progress. Please start over.")
        return redirect("social_accounts:connect", workspace_id=workspace_id)

    token = data["token"]
    username = split_connection_token(token)[1]
    connected_ids = set(
        SocialAccount.objects.filter(workspace_id=workspace_id, platform=REDDIT).values_list(
            "account_platform_id", flat=True
        )
    )
    moderated = [{**sub, "already_connected": sub["id"] in connected_ids} for sub in data["subreddits"]]

    def _render(other=""):
        return render(
            request,
            "social_accounts/reddit_select.html",
            {"workspace_id": workspace_id, "username": username, "subreddits": moderated, "other": other},
        )

    if request.method != "POST":
        return _render()

    other_raw = request.POST.get("other_subreddit", "").strip()
    other = clean_subreddit_name(other_raw) if other_raw else None
    if other_raw and not other:
        messages.error(request, f"“{other_raw}” is not a subreddit name. Use the form r/name.")
        return _render(other_raw)

    selected_ids = set(request.POST.getlist("selected_subreddits"))
    names = [sub["subreddit"] for sub in moderated if sub["id"] in selected_ids]
    if other and other.lower() not in {name.lower() for name in names}:
        names.append(other)
    if not names:
        messages.error(request, "Select at least one subreddit.")
        return _render(other_raw)

    connected, failed = [], False
    for name in names:
        try:
            # Asked fresh for each rather than trusted from the session: this
            # is also what proves a typed-in subreddit exists and can be read.
            provider = _get_provider_for_platform(REDDIT, request.org.id, subreddit=name)
            profile = provider.get_profile(token)
        except ProviderError as exc:
            logger.warning("Reddit: r/%s could not be connected: %s", name, exc)
            messages.error(request, f"Could not connect r/{name}: Reddit did not find it or will not show it.")
            failed = True
            continue
        if profile.extra.get("is_banned"):
            messages.error(request, f"Could not connect r/{name}: u/{username} is banned there.")
            failed = True
            continue
        _create_or_update_account(
            workspace_id=workspace_id,
            platform=REDDIT,
            profile=profile,
            access_token=token,
            authorizing_user=request.user,
        )
        connected.append(profile.handle or f"r/{name}")

    if connected:
        messages.success(request, f"Connected {', '.join(connected)}. Posts will appear as u/{username}.")
    if failed and not connected:
        return _render(other_raw)

    request.session.pop(REDDIT_SELECT_SESSION_KEY, None)
    return redirect("calendar:calendar", workspace_id=workspace_id)


def connection_is_shared(account) -> bool:
    """Whether another Reddit account still posts through this one's connection.

    One Reddit login can serve several subreddits, each its own account here.
    Disconnecting one must not delete the connection the others rely on. The
    token is encrypted at rest, so it is compared in Python; an organization
    has a handful of Reddit accounts at most.
    """
    connection = split_connection_token(account.oauth_access_token)[0]
    if not connection:
        return False
    others = SocialAccount.objects.filter(
        platform=REDDIT, workspace__organization_id=account.workspace.organization_id
    ).exclude(pk=account.pk)
    return any(split_connection_token(other.oauth_access_token)[0] == connection for other in others)
