"""Background tasks for social account health checks."""

import logging

from background_task import background
from django.utils import timezone

from apps.common import quota
from providers.exceptions import QuotaExceededError

from .webhooks import retry_failed_subscription

logger = logging.getLogger(__name__)

# Platforms whose stored token is only usable for a bounded window and whose
# refresh credential is the token itself, so an account with no recorded
# expiry must still be refreshed. See the bootstrap in check_social_account_health.
EXPIRY_BOOTSTRAP_PLATFORMS = ("bluesky", "threads")


@background(schedule=0)
def check_social_account_health(account_id: str):
    """Maintain account health without scheduling historical analytics work."""
    from apps.analytics.signals import suppress_analytics_backfills

    # Some platform-specific checks reload the account before saving tokens.
    # An instance flag alone does not cover those saves; a scoped guard does.
    with suppress_analytics_backfills():
        _check_social_account_health(account_id)


def _check_social_account_health(account_id: str):
    """Check health of a single social account.

    Validates the OAuth token by calling get_profile(). If the token
    is expiring soon, attempts to refresh it first.
    """
    from providers import get_provider

    from .error_messages import friendly_health_check_error, quota_blocked_message
    from .models import SocialAccount

    try:
        account = SocialAccount.objects.get(id=account_id)
    except SocialAccount.DoesNotExist:
        logger.warning("Health check: account %s not found, skipping", account_id)
        return

    if account.platform == "youtube":
        from django.conf import settings

        from .youtube_compliance import check_connection

        check_connection(account, enforce=settings.YOUTUBE_COMPLIANCE_ENFORCEMENT)
        return

    # Resolve per-account credentials via the shared resolver: org/.env app creds
    # plus per-account federation metadata (Mastodon instance_url behind an SSRF
    # check, Bluesky pds_url, Instagram ig_user_id). Shared with the publish engine
    # and inbox sync so every get_provider call resolves credentials identically.
    from apps.publisher.engine import _resolve_publish_credentials

    credentials = _resolve_publish_credentials(account)

    try:
        provider = get_provider(account.platform, credentials)
    except ValueError:
        logger.error("Health check: no provider for platform %s", account.platform)
        return

    # Accounts on these platforms that were connected before we recorded
    # token_expires_at need a one-shot refresh to populate it; without this,
    # is_token_expiring_soon stays False forever (it can't judge an unknown
    # expiry) and the token is never rotated. Both platforms rotate on a fixed
    # schedule — Bluesky's accessJwt within hours, Threads' long-lived token at
    # 60 days — so a refresh is always the right move when expiry is unknown.
    # Platforms whose refresh token outlives the access token are deliberately
    # left out: for them an unknown expiry means nothing needs doing yet.
    needs_expiry_bootstrap = account.platform in EXPIRY_BOOTSTRAP_PLATFORMS and account.token_expires_at is None
    if (account.is_token_expiring_soon or needs_expiry_bootstrap) and account.oauth_refresh_token:
        try:
            account.refresh_oauth_token(provider, enqueue_backfill=False)
            account.last_error = ""
            logger.info("Health check: refreshed token for %s", account)
        except Exception as e:
            logger.warning("Health check: token refresh failed for %s: %s", account, e)
            account.connection_status = SocialAccount.ConnectionStatus.TOKEN_EXPIRING
            account.last_error = friendly_health_check_error(e)

    # A block already recorded means the platform has told us it will refuse
    # until the window rolls over. Probing anyway spends a unit from the very
    # budget that is exhausted — and on YouTube that budget is also what
    # reconnecting draws on, so the probe competes with the recovery it is
    # trying to detect.
    #
    # Skipped rather than returned early so the card records the quota block.
    # Any refreshed token is already saved. The refresh itself is unaffected —
    # Google meters the token endpoint separately from the Data API.
    #
    # ``read_scope`` rather than a literal, so this, the inbox poll and the
    # analytics sync resolve one breaker row instead of three that never meet.
    credential = quota.credential_key(credentials)
    scope = quota.read_scope(account.platform)
    blocked_until = quota.quota_blocked_until(account.platform, credential, scope)

    if blocked_until:
        # Deliberately no status change: a spent budget says nothing about the
        # grant, and the last check's verdict is still the best one we have.
        logger.info(
            "Health check probe deferred for %s: %s quota blocked until %s",
            account,
            account.platform,
            blocked_until.isoformat(),
        )
        # Say so on the card. Leaving ``last_error`` untouched showed a healthy
        # CONNECTED account for the whole outage while its inbox, analytics and
        # publishing all silently did nothing — the opposite of what recording
        # the block was for.
        account.last_error = quota_blocked_message(account.platform, blocked_until)
    else:
        # Validate token by fetching profile
        try:
            profile = provider.get_profile(account.oauth_access_token)
            account.follower_count = profile.follower_count
            # Provider CDNs (TikTok, Meta) return signed avatar URLs that
            # expire; display names and handles can also change on-platform.
            # Guard each write so a transient empty response doesn't wipe
            # previously-good values.
            # linkedin_company inherits /v2/me, which describes the member and
            # not the page. Keep the page name and logo saved at connect time.
            # A LinkedIn URN is never a displayable avatar URL.
            is_page = account.platform == "linkedin_company"
            if profile.avatar_url and not is_page and not profile.avatar_url.startswith("urn:"):
                account.avatar_url = profile.avatar_url
            if profile.name and not is_page:
                account.account_name = profile.name
            if profile.handle and not is_page:
                account.account_handle = profile.handle
            if account.connection_status != SocialAccount.ConnectionStatus.TOKEN_EXPIRING:
                account.connection_status = SocialAccount.ConnectionStatus.CONNECTED
            account.last_error = ""
        except QuotaExceededError as e:
            # YouTube reports a spent daily quota as a 403. It says nothing about
            # the OAuth grant, so do not turn a recoverable platform budget window
            # into ERROR — that would remove the account from this scheduler's
            # CONNECTED/TOKEN_EXPIRING selection until someone reconnects it.
            logger.warning("Health check: quota exhausted for %s: %s", account, e)
            # Arm the breaker. This check runs on its own schedule and can be
            # the first to learn the budget is spent; recording nothing left the
            # inbox and the analytics sync to each rediscover it at the cost of
            # another doomed request against the same exhausted client budget.
            quota.trip_from_exception(account.platform, credential, e)
            if account.connection_status in (
                SocialAccount.ConnectionStatus.CONNECTED,
                SocialAccount.ConnectionStatus.ERROR,
            ):
                account.connection_status = SocialAccount.ConnectionStatus.CONNECTED
            account.last_error = friendly_health_check_error(e)
        except Exception as e:
            logger.warning("Health check: profile fetch failed for %s: %s", account, e)
            account.connection_status = SocialAccount.ConnectionStatus.ERROR
            account.last_error = friendly_health_check_error(e)

    account.last_health_check_at = timezone.now()
    fields = [
        "follower_count",
        "avatar_url",
        "account_name",
        "account_handle",
        "connection_status",
        "last_error",
        "last_health_check_at",
        "updated_at",
    ]
    # Tokens were saved inside the shared refresh lock. Saving only metadata
    # here preserves any publisher refresh that happened during get_profile.
    account._skip_analytics_backfill = True
    try:
        account.save(update_fields=fields)
    finally:
        del account._skip_analytics_backfill

    # A fix for a broken subscription is worthless if nothing re-runs it; this
    # is the only thing that does so unattended. Bounded inside
    # ``retry_failed_subscription`` so a hopeless account isn't retried forever.
    retry_failed_subscription(account)


@background(schedule=0)
def schedule_all_health_checks():
    """Enqueue individual health checks for all active accounts.

    A YouTube channel verified within ``HEALTH_CHECK_SKIP_HOURS`` is left out:
    the daily compliance check already covers it, and each YouTube check spends
    Data API units every channel of the deployment shares. An on-demand check
    (after an error, say) still runs; only this six-hourly round skips it.
    """
    from datetime import timedelta

    from django.db.models import Q

    from .models import SocialAccount
    from .youtube_compliance import HEALTH_CHECK_SKIP_HOURS

    recently_verified = Q(
        platform="youtube",
        youtube_authorization_checked_at__gt=timezone.now() - timedelta(hours=HEALTH_CHECK_SKIP_HOURS),
    )
    accounts = (
        SocialAccount.objects.filter(
            connection_status__in=[
                SocialAccount.ConnectionStatus.CONNECTED,
                SocialAccount.ConnectionStatus.TOKEN_EXPIRING,
            ]
        )
        .exclude(recently_verified)
        .values_list("id", flat=True)
    )

    count = 0
    for account_id in accounts:
        check_social_account_health(str(account_id))
        count += 1

    logger.info("Scheduled health checks for %d accounts", count)
