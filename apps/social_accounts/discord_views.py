"""Connecting a Discord channel, and the page that names it.

Discord's consent screen is where the person picks the server and the channel,
and the token response carries a webhook for that channel (see
``providers/discord.py``). What Discord does not say is what the channel is
called. So a connection starts out named after its server, and the settings
page here asks for the channel's name once. The same page holds the name the
posts appear under and a button that sends a test message.

How a Discord account uses the shared ``SocialAccount`` fields:

* ``account_platform_id``: the channel's id.
* ``account_name``: the channel, as ``#name``. Until it has been named, the
  server's name.
* ``account_handle``: the server's name, once the channel has been named.
* ``avatar_url``: the server's icon.
* ``oauth_access_token``: the encoded webhook (``WebhookRef``).
"""

import contextlib
import logging
from dataclasses import replace

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django_ratelimit.decorators import ratelimit

from apps.credentials.models import PlatformCredential
from apps.members.decorators import require_permission
from providers.discord import (
    MAX_WEBHOOK_NAME_LENGTH,
    WebhookRef,
    clean_webhook_name,
    webhook_avatar_url,
)
from providers.exceptions import ProviderError, RateLimitError
from providers.types import PublishContent

from .models import SocialAccount
from .views import _create_or_update_account

logger = logging.getLogger(__name__)

DISCORD = PlatformCredential.Platform.DISCORD
MAX_CHANNEL_NAME_LENGTH = 100

TEST_MESSAGE = "This channel is connected to BrightBean. Scheduled posts will appear here."

# How long the composer's preview trusts what Discord last said about the name
# and picture a channel's messages appear under, and how long it waits before
# asking again after Discord did not answer.
POSTING_IDENTITY_TTL = 600
POSTING_IDENTITY_RETRY = 60


def is_named(account) -> bool:
    """Whether the person has told us what this channel is called."""
    return bool(account.account_handle)


def server_name(account) -> str:
    """The Discord server ``account`` posts to."""
    return account.account_handle or account.account_name


def clean_channel_name(raw: str) -> str:
    """``#announcements`` from whatever was typed, or "" if nothing usable was."""
    name = " ".join((raw or "").split()).lstrip("#").strip()[:MAX_CHANNEL_NAME_LENGTH]
    return f"#{name}" if name else ""


def _identity_cache_key(account) -> str:
    return f"discord:posting-identity:{account.pk}"


def forget_posting_identity(account) -> None:
    cache.delete(_identity_cache_key(account))


def posting_identity(account) -> dict:
    """The name and picture this channel's messages appear under.

    They belong to the webhook and can be changed in Discord at any time, so
    they are read from Discord rather than stored, at most once every ten
    minutes per channel. For the composer's preview: when Discord does not
    answer, the server's name and icon stand in, which is what a new
    connection posts under.
    """
    key = _identity_cache_key(account)
    cached = cache.get(key)
    if cached is not None:
        return cached
    identity = {"name": server_name(account), "avatar_url": account.avatar_url or ""}
    ttl = POSTING_IDENTITY_RETRY
    try:
        hook = _provider_for(account).get_webhook(account.oauth_access_token, timeout=3.0)
        ref = WebhookRef.parse(account.oauth_access_token)
        identity = {
            "name": hook.get("name") or identity["name"],
            "avatar_url": webhook_avatar_url(ref.webhook_id, hook.get("avatar")),
        }
        ttl = POSTING_IDENTITY_TTL
    except Exception as exc:
        logger.info("Discord: posting identity for %s not read (%s)", account.pk, type(exc).__name__)
    cache.set(key, identity, ttl)
    return identity


def _provider_for(account):
    from apps.publisher.engine import _resolve_publish_credentials
    from providers import get_provider

    return get_provider(DISCORD, _resolve_publish_credentials(account))


def connect_discord_channel(*, provider, tokens, workspace_id, authorizing_user=None):
    """Store the channel a Discord grant just handed us.

    Returns ``(account, needs_name)``. Connecting a channel that is already
    connected (a reconnect) gets a new webhook from Discord every time; the
    account keeps its channel name, the new webhook takes over the old one's
    name and picture, and the old webhook is deleted so they do not pile up in
    the server's integration list.
    """
    profile = provider.profile_from_grant(tokens)
    # "" when Discord would not tell us; ``profile.name`` is then a placeholder.
    guild_name = (profile.extra or {}).get("guild_name", "")
    existing = SocialAccount.objects.filter(
        workspace_id=workspace_id,
        platform=DISCORD,
        account_platform_id=profile.platform_id,
    ).first()
    old_token = existing.oauth_access_token if existing else ""

    if existing is not None and is_named(existing):
        profile = replace(
            profile,
            name=existing.account_name,
            handle=guild_name or existing.account_handle,
            avatar_url=profile.avatar_url or existing.avatar_url or None,
        )
    elif existing is not None:
        profile = replace(
            profile,
            name=guild_name or existing.account_name,
            avatar_url=profile.avatar_url or existing.avatar_url or None,
        )

    account = _create_or_update_account(
        workspace_id=workspace_id,
        platform=DISCORD,
        profile=profile,
        authorizing_user=authorizing_user,
        access_token=tokens.access_token,
        refresh_token=None,
        expires_in=None,
    )

    _carry_posting_identity(
        provider,
        new_token=tokens.access_token,
        old_token=old_token,
        guild_name=guild_name,
        guild_icon_url=(profile.extra or {}).get("guild_icon_url", ""),
    )
    forget_posting_identity(account)
    if old_token and old_token != tokens.access_token:
        try:
            provider.revoke_token(old_token)
        except Exception:
            logger.warning("Discord: could not delete the replaced webhook for %s", account.pk, exc_info=True)

    return account, not is_named(account)


def _carry_posting_identity(provider, *, new_token, old_token, guild_name, guild_icon_url):
    """Give a new webhook a name and a picture worth posting under.

    Discord creates the webhook with the application's name and no picture.
    A reconnect copies what the replaced webhook had, so a name or picture
    someone set (here or in Discord) survives. A first connection takes the
    server's own name and icon. Every step is best-effort: a webhook with the
    default look still posts.
    """
    name = ""
    avatar_url = ""
    if old_token and old_token != new_token:
        try:
            old = provider.get_webhook(old_token)
            name = clean_webhook_name(old.get("name") or "")
            avatar_url = webhook_avatar_url(WebhookRef.parse(old_token).webhook_id, old.get("avatar"))
        except Exception:
            logger.info("Discord: the replaced webhook could not be read; using the server's name and icon")
    name = name or clean_webhook_name(guild_name)
    image = None
    for url in (avatar_url, guild_icon_url):
        if url and image is None:
            try:
                image = provider.fetch_image(url)
            except Exception:
                logger.info("Discord: a picture for the new webhook could not be downloaded")
    if not (name or image):
        return
    try:
        provider.update_webhook(new_token, name=name or None, avatar=image)
    except Exception:
        logger.warning("Discord: could not set the new webhook's name and picture", exc_info=True)


def _settings_context(account, workspace_id, *, posting_name=None, errors=None, form=None):
    ref = None
    with contextlib.suppress(ProviderError):
        ref = WebhookRef.parse(account.oauth_access_token)
    return {
        "workspace_id": workspace_id,
        "account": account,
        "server_name": server_name(account),
        "channel_name": (form or {}).get("channel_name", account.account_name.lstrip("#") if is_named(account) else ""),
        "posting_name": (form or {}).get("posting_name", posting_name or ""),
        "posting_name_max": MAX_WEBHOOK_NAME_LENGTH,
        "channel_name_max": MAX_CHANNEL_NAME_LENGTH,
        "channel_url": ref.channel_url if ref else "",
        "is_new": not is_named(account),
        "errors": errors or {},
        "settings_active": "social_accounts",
    }


def _current_posting_name(account) -> tuple[str, str]:
    """``(name, problem)``: the name Discord has for the webhook right now."""
    try:
        return (_provider_for(account).get_webhook(account.oauth_access_token).get("name") or ""), ""
    except ProviderError as exc:
        logger.info("Discord: could not read the webhook for %s: %s", account.pk, exc)
        return "", "gone" if not getattr(exc, "retryable", True) else "unavailable"
    except Exception:
        logger.warning("Discord: could not read the webhook for %s", account.pk, exc_info=True)
        return "", "unavailable"


@login_required
@require_permission("manage_social_accounts")
def discord_channel_settings(request, workspace_id, account_id):
    """Name a Discord channel and choose the name its posts appear under."""
    account = get_object_or_404(SocialAccount.objects.for_workspace(workspace_id), id=account_id, platform=DISCORD)

    if request.method != "POST":
        posting_name, problem = _current_posting_name(account)
        context = _settings_context(account, workspace_id, posting_name=posting_name)
        context["webhook_problem"] = problem
        return render(request, "social_accounts/discord_channel.html", context)

    form = {
        "channel_name": request.POST.get("channel_name", ""),
        "posting_name": request.POST.get("posting_name", ""),
    }
    errors = {}
    was_new = not is_named(account)

    channel_name = clean_channel_name(form["channel_name"])
    if not channel_name:
        errors["channel_name"] = "Type the channel's name as it appears in Discord, for example announcements."

    posting_name = " ".join(form["posting_name"].split())
    if posting_name and not clean_webhook_name(posting_name):
        errors["posting_name"] = "Discord does not allow that name. Avoid the words “Discord” and “Clyde”."

    if not errors and posting_name:
        current_name, _problem = _current_posting_name(account)
        if posting_name != current_name:
            try:
                _provider_for(account).update_webhook(account.oauth_access_token, name=posting_name)
            except ValueError as exc:
                errors["posting_name"] = str(exc)
            except Exception:
                logger.warning("Discord: renaming the webhook for %s failed", account.pk, exc_info=True)
                errors["posting_name"] = (
                    "Discord did not accept the change. If the channel was removed or its webhook deleted, "
                    "reconnect the channel."
                )

    if errors:
        context = _settings_context(account, workspace_id, errors=errors, form=form)
        return render(request, "social_accounts/discord_channel.html", context, status=400)

    server = server_name(account)
    account.account_name = channel_name
    account.account_handle = server
    account.save(update_fields=["account_name", "account_handle", "updated_at"])
    forget_posting_identity(account)

    if was_new:
        messages.success(request, f"Connected {channel_name} on {server}.")
        return redirect("calendar:calendar", workspace_id=workspace_id)
    messages.success(request, f"Saved {channel_name}.")
    return redirect("social_accounts:list", workspace_id=workspace_id)


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="5/m", method="POST", block=True)
def discord_send_test(request, workspace_id, account_id):
    """Post a short, silent message so the person can see the channel works."""
    account = get_object_or_404(SocialAccount.objects.for_workspace(workspace_id), id=account_id, platform=DISCORD)
    try:
        _provider_for(account).publish_post(
            account.oauth_access_token,
            PublishContent(text=TEST_MESSAGE, extra={"discord_silent": True}),
        )
    except RateLimitError:
        messages.error(request, "Discord is rate-limiting this channel. Wait a minute and try again.")
    except ProviderError as exc:
        logger.warning("Discord: test message to %s failed: %s", account.pk, exc)
        # A message we wrote for a person passes through; anything else is
        # Discord's own wording and stays in the log.
        from .error_messages import friendly_publish_error

        messages.error(request, f"The test message was not sent. {friendly_publish_error(exc)}")
    except Exception:
        logger.exception("Discord: test message to %s failed", account.pk)
        messages.error(request, "The test message was not sent. Please try again.")
    else:
        messages.success(request, "Test message sent. Check the channel in Discord.")
    return redirect("social_accounts:discord_channel", workspace_id=workspace_id, account_id=account.id)
