"""Inbox sync engine - polls connected accounts for new messages."""

import logging
import re
from datetime import timedelta
from functools import partial
from typing import Any

from background_task import background
from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.db.models.fields.json import KT
from django.utils import timezone

from apps.common import quota
from apps.members.models import WorkspaceMembership
from apps.notifications.engine import notify
from apps.notifications.models import EventType
from apps.social_accounts.models import SocialAccount
from providers import get_provider
from providers.exceptions import ProviderError, QuotaExceededError, TokenExpiredError
from providers.google_errors import google_error_reasons

from .conversations import inherit_dm_assignee
from .models import InboxMessage, InboxSLAConfig
from .sentiment import analyze_sentiment
from .youtube_cadence import YouTubeCadence

logger = logging.getLogger(__name__)

# On an account's first-ever sync we may pull a historical backlog; notifications
# are suppressed for it, EXCEPT messages newer than this window — so a long-quiet
# account's genuinely-new first message still alerts instead of being swallowed.
INBOX_BACKLOG_NOTIFY_WINDOW = timedelta(hours=1)
_YOUTUBE_INBOX_REFRESH_WINDOW = timedelta(minutes=10)
# Polls a capped routine YouTube read may take in all, the first included,
# before the rest is left to the weekly deep sweep: 2,000 comment threads past
# the first poll's 500, at the 30-minute floor.
_YOUTUBE_ROUTINE_POLLS = 5

# Platforms whose provider implements the ``deep`` walk. Only YouTube needs it:
# it is the only one whose routine poll stops early to protect a shared budget,
# and so the only one with a gap for a sweep to close.
_DEEP_SWEEP_PLATFORMS = ("youtube",)

# How many accounts may advance a deep sweep or initial history import in one cycle.
#
# One, because accounts can come due together and a cycle that swept all of
# them would spend in one pass what the routine early exit saves over a week.
_DEEP_SWEEPS_PER_CYCLE = 1


# A LinkedIn comment URN ends in the comment's bare numeric id, which is what
# the inbox stored before it keyed LinkedIn comments on the URN.
_LINKEDIN_COMMENT_URN = re.compile(r"^urn:li:comment:\(.+,(\d+)\)$")


def _legacy_platform_message_id(account, platform_message_id: str) -> str | None:
    """The id an older poll may have stored this message under, if it differs.

    LinkedIn's versioned comments endpoint has no ``$URN``, so its comments
    were stored under the bare numeric ``id`` until the poll switched to the
    comment URN. Matching only the URN would import each of them again as a
    new, unread message, with the replies and assignment left on the old row.
    """
    if account.platform in ("linkedin_personal", "linkedin_company"):
        match = _LINKEDIN_COMMENT_URN.match(platform_message_id or "")
        if match:
            return match.group(1)
    return None


def _provider_failure_details(exc: Exception) -> tuple[int | None, str]:
    """Return safe diagnostics without logging provider payloads or credentials."""
    status = getattr(exc, "status_code", None)
    raw_response = getattr(exc, "raw_response", None)
    reasons = google_error_reasons(raw_response) if isinstance(raw_response, dict) else set()
    if isinstance(raw_response, dict) and raw_response.get("error") == "invalid_grant":
        reasons.add("invalid_grant")
    safe_reasons = sorted(reason for reason in reasons if re.fullmatch(r"[a-z0-9_.-]{1,80}", reason))
    return status, ",".join(safe_reasons) or "unknown"


def _refresh_grant_rejected(exc: Exception) -> bool:
    """Only a permanent refresh refusal should prompt a reconnect check."""
    from apps.social_accounts.error_messages import _RECONNECT, _classify

    try:
        return _classify(exc) == _RECONNECT
    except Exception:
        return False


def _queue_health_check(account: SocialAccount) -> None:
    from apps.social_accounts.tasks import check_social_account_health

    try:
        check_social_account_health(str(account.id), remove_existing_tasks=True)
    except Exception as exc:
        logger.error("Could not queue inbox health check for account %s: error_type=%s", account.id, type(exc).__name__)


def _stored_reply_counts(account, parent_ids: list[str]) -> dict[str, int]:
    """How many replies the inbox already holds for each of ``parent_ids``.

    Lets a history walk skip the reply pages of a thread it has already
    imported in full. Asked per page, for that page's partly embedded threads
    only, so a capped walk never aggregates the account's whole history.
    """
    return dict(
        InboxMessage.objects.filter(social_account=account, extra__parent_id__in=parent_ids)
        .annotate(parent=KT("extra__parent_id"))
        .values("parent")
        .annotate(n=Count("id"))
        .values_list("parent", "n")
    )


def _full_reply_walk_due(account) -> bool:
    """Whether this deep sweep must fetch every reply thread regardless of counts.

    A stored count can match ``totalReplyCount`` by coincidence — one reply
    deleted upstream, one added — and the deleted row lingers until the
    compliance refresh removes it, or forever where enforcement is off. The
    first sweep of each calendar month ignores the counts, so such a reply
    waits at most about a month instead of indefinitely. Keyed off the last
    completed sweep, which a cursor-resumed sweep leaves unchanged, so every
    page of one sweep makes the same choice.
    """
    last = account.inbox_last_deep_sweep_at
    if last is None:
        return False
    now = timezone.now()
    return (last.year, last.month) != (now.year, now.month)


def _since_last_full_reply_walk(account):
    """The ``since`` a full reply walk needs to emit what the skipping sweeps missed.

    The weekly sweep's ``since`` is the previous sweep, so a full walk that kept
    it would fetch a skipped reply only to drop it as older than the cutoff —
    after which nothing would ever look for it again. Every reply a skipping
    sweep could have missed was posted after the last full walk began, and that
    walk was the first sweep of the month the last sweep ran in: the start of
    that month bounds them all. Re-emitting messages already stored only
    refreshes them; ``_upsert_message`` notifies on creation alone.
    """
    last = account.inbox_last_deep_sweep_at
    return last.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def youtube_message_kwargs(account, *, since, deep: bool = False, skip_stored_replies: bool = True) -> dict:
    """Keyword arguments for ``YouTubeProvider.get_messages`` that save quota.

    The stored channel id spares the ``channels.list`` lookup on every poll.

    Reply counts go only to a routine deep sweep, the one walk whose misses the
    monthly full walk recovers. A first import or an explicit backfill has no
    later walk reaching back that far, and little stored to save on, so it
    fetches every reply thread. ``skip_stored_replies=False`` is that choice for
    callers that also sweep deep.
    """
    kwargs: dict = {"since": since, "deep": deep}
    if account.account_platform_id:
        kwargs["channel_id"] = account.account_platform_id
    if deep and since is not None and skip_stored_replies:
        if _full_reply_walk_due(account):
            kwargs["since"] = min(since, _since_last_full_reply_walk(account))
        else:
            kwargs["stored_reply_counts"] = partial(_stored_reply_counts, account)
    return kwargs


def _is_recent(ts):
    """True if a provider message timestamp falls within the backlog-notify window."""
    if ts is None:
        return False
    if timezone.is_naive(ts):
        ts = timezone.make_aware(ts, timezone.get_default_timezone())
    return ts >= timezone.now() - INBOX_BACKLOG_NOTIFY_WINDOW


def _related_post_key(extra: dict | None) -> str:
    """The post id a message hangs off, as PlatformPost stores it.

    Providers report the platform's own id (Facebook's is ``PAGEID_POSTID``);
    ``stored_post_id`` is the stripped form that matches
    ``PlatformPost.platform_post_id``. Fall back to the raw id for providers
    that don't strip.
    """
    return str((extra or {}).get("stored_post_id") or (extra or {}).get("post_id") or "")


def resolve_related_posts(account, messages) -> dict[str, Any]:
    """Map post ids in a batch of messages to this account's PlatformPost pks.

    One query for the whole batch rather than one per message — an active Page
    polls dozens of comments spread over a handful of posts.
    """
    from apps.composer.models import PlatformPost

    post_ids = {_related_post_key(getattr(msg, "extra", None)) for msg in messages}
    post_ids.discard("")
    if not post_ids:
        return {}

    return {
        platform_post_id: pk
        for platform_post_id, pk in PlatformPost.objects.filter(
            social_account=account,
            platform_post_id__in=post_ids,
        ).values_list("platform_post_id", "id")
    }


class InboxSyncEngine:
    """Syncs inbox messages from all connected social accounts."""

    def run_cycle(self):
        """Run one full inbox cycle: poll every connected account, then check SLAs.

        Single shared entry point for the ``run_inbox_sync`` management command
        and the recurring ``run_inbox_sync_cycle`` background task, so the two
        never diverge.
        """
        self.sync_all()
        self.check_sla()

    def sync_all(self):
        """Poll each connected account for new messages."""
        accounts = list(
            SocialAccount.objects.filter(
                connection_status=SocialAccount.ConnectionStatus.CONNECTED,
            ).select_related("workspace")
        )
        # Once per pass: each YouTube channel's interval depends on its comment
        # volume and whether anyone uses its workspace (``youtube_cadence``).
        cadence = YouTubeCadence.for_accounts(accounts)

        # One dict for the whole pass. Accounts overwhelmingly share a single
        # OAuth client, so without it the breaker costs a query per account to
        # answer the same question — see apps.common.quota.quota_blocked_until.
        quota_cache: dict = {}
        # What this pass cost, per platform. Reported at the end because the
        # useful question is never "what did one poll cost" but "how close is
        # the day to 10,000?" — and a per-cycle number multiplies straight out
        # to a daily one. Without it the first sign of an exhausted budget is a
        # user reporting their accounts have gone dead, which is how this was
        # found the first time.
        spend: dict[str, int] = {}
        # Mutable so ``_claim_deep_sweep`` can spend from it; a list rather than
        # an int because the count has to survive being passed down.
        budget = [_DEEP_SWEEPS_PER_CYCLE]

        for account in accounts:
            try:
                self._sync_account(account, quota_cache=quota_cache, spend=spend, budget=budget, cadence=cadence)
            except Exception:
                logger.exception("Inbox sync failed for account %s", account.id)

        if spend:
            logger.info(
                "Inbox cycle quota spend: %s",
                ", ".join(f"{platform}={units}" for platform, units in sorted(spend.items())),
            )

    def _poll_is_too_soon(self, account, cadence=None, min_poll_seconds=None) -> bool:
        """Whether this account's interval says to leave it alone this cycle.

        The cycle runs every 5 minutes for everyone; this is what lets a
        platform with a shared daily budget opt out of most of those passes
        without slowing the platforms that have no such limit. A YouTube
        channel's interval comes from ``cadence`` when the cycle built one;
        ``min_poll_seconds`` overrides both, for a poll someone is waiting on.
        """
        if min_poll_seconds is not None:
            minimum = min_poll_seconds
        elif cadence is not None and account.platform == "youtube":
            minimum = cadence.interval_seconds(account)
        else:
            minimum = settings.INBOX_PLATFORM_MIN_POLL_SECONDS.get(account.platform)
        if not minimum or account.inbox_last_polled_at is None:
            return False
        return account.inbox_last_polled_at > timezone.now() - timedelta(seconds=minimum)

    def _deep_sweep_due(self, account, cadence=None) -> bool:
        """Whether this account is due a full walk of its comment history.

        A null stamp is *not* due: this account is still importing its initial
        history through a separate, resumable cursor. Nor is a channel whose
        workspace nobody uses: the sweep finds late replies for a person to
        answer, and there is none; it resumes once someone is back.
        """
        if cadence is not None and not cadence.workspace_used(account):
            return False
        if (
            account.platform not in _DEEP_SWEEP_PLATFORMS
            or account.inbox_last_deep_sweep_at is None
            or account.inbox_initial_backfill_cursor
        ):
            return False
        return bool(account.inbox_deep_sweep_cursor) or account.inbox_last_deep_sweep_at <= timezone.now() - timedelta(
            seconds=settings.INBOX_DEEP_SWEEP_SECONDS
        )

    def _claim_deep_sweep(self, budget) -> bool:
        """Take this cycle's sweep slot, if one is left.

        Called only once ``_deep_sweep_due`` has said yes, so a cycle whose
        accounts are all up to date never touches the budget.
        """
        if budget is None:
            return True
        if budget[0] <= 0:
            return False
        budget[0] -= 1
        return True

    def _mark_polled(
        self,
        account,
        *,
        deep: bool = False,
        imported: bool = False,
        started_at=None,
        next_page_token: str | None = None,
        instagram_dm_poll_state: dict | None = None,
        routine_state: tuple[str, object, int, object] | None = None,
    ) -> None:
        """Record that this account has been polled, so the floor can hold it off.

        Stamped after a failed provider call as well as a successful one: a
        platform that just refused us is not one to come back to in five
        minutes. The one exception is a quota refusal, where the breaker — not
        this clock — is what holds the account back, and re-stamping would
        outlast it.

        ``imported`` gates the sweep baseline. A capped walk stores its cursor
        instead of claiming completion; a failure cannot advance either.
        ``routine_state`` is a routine YouTube poll's ``(cursor, since, polls, newest)``.
        """
        now = timezone.now()
        fields = ["inbox_last_polled_at"]
        account.inbox_last_polled_at = now
        if imported and account.platform == "instagram" and instagram_dm_poll_state is not None:
            account.instagram_dm_poll_state = instagram_dm_poll_state
            fields.append("instagram_dm_poll_state")
        if routine_state is not None:
            (
                account.inbox_routine_cursor,
                account.inbox_routine_since,
                account.inbox_routine_polls,
                account.inbox_routine_newest,
            ) = routine_state
            fields.extend(
                ["inbox_routine_cursor", "inbox_routine_since", "inbox_routine_polls", "inbox_routine_newest"]
            )
        if imported and account.platform == "youtube":
            if deep:
                sweep_start = account.inbox_deep_sweep_started_at or started_at
                account.inbox_deep_sweep_cursor = next_page_token or ""
                account.inbox_deep_sweep_started_at = sweep_start if next_page_token else None
                fields.extend(["inbox_deep_sweep_cursor", "inbox_deep_sweep_started_at"])
                if not next_page_token:
                    # Use the start, not the end: a reply arriving on a page
                    # already fetched during this sweep must remain eligible.
                    account.inbox_last_deep_sweep_at = sweep_start
                    fields.append("inbox_last_deep_sweep_at")
            elif account.inbox_last_deep_sweep_at is None:
                history_start = account.inbox_initial_backfill_started_at or started_at
                account.inbox_initial_backfill_cursor = next_page_token or ""
                account.inbox_initial_backfill_started_at = history_start if next_page_token else None
                fields.extend(["inbox_initial_backfill_cursor", "inbox_initial_backfill_started_at"])
                if not next_page_token:
                    account.inbox_last_deep_sweep_at = history_start
                    fields.append("inbox_last_deep_sweep_at")
        elif deep or (imported and account.inbox_last_deep_sweep_at is None):
            account.inbox_last_deep_sweep_at = started_at or now
            fields.append("inbox_last_deep_sweep_at")
        account.save(update_fields=[*fields, "updated_at"])

    def _sync_account(
        self,
        account,
        *,
        quota_cache=None,
        spend=None,
        budget=None,
        cadence=None,
        min_poll_seconds=None,
        respect_cap=False,
    ):
        """Sync messages for a single social account.

        ``min_poll_seconds`` marks a poll someone is waiting on (opening the
        inbox): it replaces the routine interval and is exempt from the daily
        inbox cap, which exists to stop polls nobody asked for, unless
        ``respect_cap`` (an API or MCP read, which a script may repeat).
        """
        from apps.publisher.engine import _resolve_publish_credentials

        if self._poll_is_too_soon(account, cadence, min_poll_seconds):
            return

        try:
            credentials = _resolve_publish_credentials(account)
            if account.platform == "instagram":
                credentials["instagram_dm_poll_state"] = account.instagram_dm_poll_state
            provider = get_provider(account.platform, credentials)
        except ValueError:
            logger.warning("No provider for platform %s", account.platform)
            return

        # The platform has already said "not until later". Polling anyway spends
        # a request to be refused and — on YouTube, where the budget is shared
        # across every account on this deployment — takes the refusal out of the
        # same pool that reconnecting and a new video's first comment need.
        credential = quota.credential_key(getattr(provider, "credentials", None))
        # ``read_scope`` rather than a literal: a platform that meters one pool
        # names it "", and hardcoding "data" here wrote a row the analytics sync
        # — which resolves the same scope from the same map — never looked up.
        scope = quota.read_scope(account.platform)
        blocked_until = quota.quota_blocked_until(account.platform, credential, scope, cache=quota_cache)
        if blocked_until:
            logger.info(
                "Inbox poll skipped for account %s: %s quota blocked until %s",
                account.id,
                account.platform,
                blocked_until.isoformat(),
            )
            return
        if (min_poll_seconds is None or respect_cap) and self._daily_cap_reached(account, credential):
            return

        last_msg = (
            InboxMessage.objects.filter(social_account=account)
            .order_by("-received_at")
            .values_list("received_at", flat=True)
            .first()
        )
        # First-sync suppression is per message *type*, not per account. An
        # account that has been polling DMs for months is not "first sync", but
        # the day comment polling starts working its whole comment backlog
        # arrives at once — and would notify every owner and manager for each
        # one. A type we have never seen before is a backlog by definition.
        seen_types = set(
            InboxMessage.objects.filter(social_account=account).values_list("message_type", flat=True).distinct()
        )

        # One tally per account. The provider accumulates, so without this an
        # account would inherit whatever the previous one spent.
        provider.reset_quota_counter()

        deep = self._deep_sweep_due(account, cadence) and self._claim_deep_sweep(budget)
        poll_started_at = timezone.now()
        # The sweep exists to find what the routine poll's early exit missed —
        # which is, by definition, older than the newest message already
        # imported. Reusing that high-water mark as ``since`` would filter those
        # messages out again after paying for the whole walk, leaving a sweep
        # that costs everything and recovers nothing. The window that matters is
        # "since we last walked the history", so use that.
        # A routine poll reads down to the newest stored message (less the
        # provider's lookback) and stops at its page cap. One that stops there
        # starts a walk: the next polls resume from the page it stopped on,
        # from the same "since" (``None`` included): read from the newest
        # message instead, which the capped poll just stored, they would skip
        # what lies between, and those comments would wait for the weekly deep
        # sweep. A walk with no page is one whose resumed poll failed: it
        # starts again from the top, and the failure counts against its polls.
        #
        # When a walk ends, the next poll reads from the newest message of the
        # walk's FIRST poll, not from the newest stored: a resumed, older page
        # can hold a reply newer than a top-level comment posted after that
        # first poll, which the reply would hide.
        routine = account.platform == "youtube" and not deep and account.inbox_last_deep_sweep_at is not None
        walking = routine and account.inbox_routine_polls > 0
        if deep:
            since = account.inbox_last_deep_sweep_at
            page_token = account.inbox_deep_sweep_cursor or None
        elif walking:
            since = account.inbox_routine_since
            page_token = account.inbox_routine_cursor or None
        else:
            since = (account.inbox_routine_newest if routine else None) or last_msg
            page_token = None
        # Read before the poll: a channel whose history is imported has no
        # backlog left, so a routine poll's first comment is news, however long
        # ago it came. Not a deep sweep's: it finds late, old replies, which
        # notify only when recent, as before.
        imported_before = account.platform == "youtube" and account.inbox_last_deep_sweep_at is not None and not deep
        next_page_token = None
        routine_page_token = None
        history_message_ids: set[int] = set()

        try:
            if account.platform == "youtube":
                messages = self._get_youtube_messages(account, provider, since, deep=deep, page_token=page_token)
                if messages is not None:
                    next_page_token = getattr(messages, "next_page_token", None)
                    routine_page_token = next_page_token if routine else None
                    if account.inbox_initial_backfill_cursor and self._claim_deep_sweep(budget):
                        history = self._get_youtube_messages(
                            account, provider, None, page_token=account.inbox_initial_backfill_cursor
                        )
                        if history is not None:
                            history_message_ids = {id(msg) for msg in history}
                            messages = [*messages, *history]
                            next_page_token = getattr(history, "next_page_token", None)
                        else:
                            # A disconnected account did not advance its cursor.
                            next_page_token = account.inbox_initial_backfill_cursor
                    elif account.inbox_initial_backfill_cursor:
                        next_page_token = account.inbox_initial_backfill_cursor
            else:
                messages = provider.get_messages(access_token=account.oauth_access_token, since=since)
        except NotImplementedError:
            return
        except QuotaExceededError as exc:
            # Must precede ProviderError: QuotaExceededError subclasses
            # RateLimitError, so the broader clause would swallow it and the
            # next poll five minutes later would spend another doomed request.
            quota.trip_from_exception(account.platform, credential, exc, cache=quota_cache)
            return
        except ProviderError as exc:
            status, reason = _provider_failure_details(exc)
            logger.warning(
                "get_messages() failed for account %s (%s): status=%s reason=%s",
                account.id,
                account.platform,
                status,
                reason,
            )
            # A 400 on a resumed poll is YouTube refusing its page token: the
            # poll's other parameters are the ones a poll from the top sends.
            self._mark_polled(account, routine_state=self._restart_routine(account, walking, drop_page=status == 400))
            return
        except Exception:
            logger.exception(
                "get_messages() failed for account %s (%s)",
                account.id,
                account.platform,
            )
            self._mark_polled(account, routine_state=self._restart_routine(account, walking, drop_page=False))
            return
        finally:
            # In a finally because a call that failed partway still bought the
            # pages it read before the failure, and a tally that only counted
            # successes would understate the day's spend exactly when it
            # matters most.
            self._record_spend(provider, account, spend, credential=credential)

        if messages is None:
            self._mark_polled(account)
            return
        if account.platform == "youtube":
            logger.info("YouTube inbox poll completed for account %s: %s messages", account.id, len(messages))

        related_posts = resolve_related_posts(account, messages)

        for msg in messages:
            # Suppress notifications for the historical backlog pulled the first
            # time we see a message type, but still alert for genuinely recent
            # messages: a long-quiet account's first real message also looks like
            # a backlog, so a blanket mute would silently swallow it.
            # backfill_inbox seeds explicit history silently (notify=False).
            is_backlog = msg.message_type not in seen_types and not imported_before
            notify_new = (not is_backlog or _is_recent(msg.timestamp)) and id(msg) not in history_message_ids
            self._upsert_message(
                account,
                msg,
                notify=notify_new,
                related_post_id=related_posts.get(_related_post_key(msg.extra)),
            )

        routine_state = None
        if routine:
            polls = (account.inbox_routine_polls if walking else 0) + 1
            if walking:
                newest = account.inbox_routine_newest
            else:
                newest = max((m.timestamp for m in messages if m.timestamp), default=None)
            if routine_page_token and polls < _YOUTUBE_ROUTINE_POLLS:
                routine_state = (routine_page_token, since, polls, newest)
            elif walking:
                # The walk is over (caught up, or given up after its last
                # poll): the next poll reads from its first poll's newest.
                routine_state = ("", None, 0, newest)
            else:
                routine_state = ("", None, 0, None)

        self._mark_polled(
            account,
            deep=deep,
            imported=True,
            started_at=poll_started_at,
            next_page_token=next_page_token,
            instagram_dm_poll_state=getattr(messages, "poll_state", None),
            routine_state=routine_state,
        )

    @staticmethod
    def _restart_routine(account, walking: bool, *, drop_page: bool) -> tuple[str, object, int, object] | None:
        """After a poll of a walk fails: keep the walk and count the poll.

        Counted, a walk whose polls keep failing still ends. Only a page token
        YouTube refused (``drop_page``) is dropped, so the next poll starts from
        the top under the same since: any other failure (a network error, an
        outage) resumes from the same page instead of buying again the pages
        already read.
        """
        if not walking:
            return None
        polls = account.inbox_routine_polls + 1
        if polls >= _YOUTUBE_ROUTINE_POLLS:
            return ("", None, 0, account.inbox_routine_newest)
        cursor = "" if drop_page else account.inbox_routine_cursor
        return (cursor, account.inbox_routine_since, polls, account.inbox_routine_newest)

    def _record_spend(self, provider, account, spend, *, credential=None) -> None:
        """Add what this account's poll cost to the cycle's running total.

        Reads ``last_call_quota_units``, which providers that meter a shared
        budget set and the rest leave at zero — so platforms without one simply
        never appear in the tally. YouTube's spend is also booked against the
        quota day, which is what ``_daily_cap_reached`` reads.
        """
        units = getattr(provider, "last_call_quota_units", 0) or 0
        if not units:
            return
        if spend is not None:
            spend[account.platform] = spend.get(account.platform, 0) + units
        if account.platform == "youtube" and credential is not None and isinstance(units, int):
            try:
                quota.book_spend(account.platform, credential, "inbox", units)
            except Exception:
                logger.exception("Could not book inbox quota spend for account %s", account.id)

    def _daily_cap_reached(self, account, credential) -> bool:
        """Whether routine YouTube polls have spent today's inbox share.

        The share (``INBOX_YOUTUBE_DAILY_UNITS``) leaves the rest of the
        project's daily budget to publishing, thumbnails, analytics and the
        compliance checks, which fail until midnight Pacific once it is gone.
        """
        cap = settings.INBOX_YOUTUBE_DAILY_UNITS
        if account.platform != "youtube" or not cap:
            return False
        spent = quota.spent_today(account.platform, credential, "inbox")
        if spent < cap:
            return False
        logger.info("Inbox poll skipped for account %s: %s inbox units spent today (cap %s)", account.id, spent, cap)
        return True

    def _get_youtube_messages(self, account, provider, since, *, deep: bool = False, page_token: str | None = None):
        """Refresh a stale YouTube token, with one auth retry and no backfill fan-out.

        ``deep`` is passed straight through to the provider, which is where it
        decides how far to page; nothing about the token dance changes with it.
        """
        account.refresh_from_db(
            fields=["oauth_access_token", "oauth_refresh_token", "token_expires_at", "connection_status"]
        )
        if account.connection_status != SocialAccount.ConnectionStatus.CONNECTED:
            return None
        message_kwargs = youtube_message_kwargs(account, since=since, deep=deep)
        if page_token:
            message_kwargs["page_token"] = page_token
        access_token = account.oauth_access_token
        refresh_attempted = False
        refresh_failed = None
        if account.oauth_refresh_token and account.token_expires_within(_YOUTUBE_INBOX_REFRESH_WINDOW):
            refresh_attempted = True
            try:
                access_token = account.refresh_oauth_token(provider, enqueue_backfill=False)
            except Exception as exc:
                refresh_failed = exc
                status, reason = _provider_failure_details(exc)
                logger.warning(
                    "YouTube inbox preflight refresh failed for account %s: status=%s reason=%s",
                    account.id,
                    status,
                    reason,
                )
                if _refresh_grant_rejected(exc):
                    _queue_health_check(account)

        try:
            return provider.get_messages(access_token=access_token, **message_kwargs)
        except TokenExpiredError as exc:
            status, reason = _provider_failure_details(exc)
            logger.warning(
                "YouTube inbox token rejected for account %s: status=%s reason=%s",
                account.id,
                status,
                reason,
            )

        # Another worker may have rotated the token while this account was being
        # polled. Prefer its persisted token before spending a second refresh.
        account.refresh_from_db(
            fields=["oauth_access_token", "oauth_refresh_token", "token_expires_at", "connection_status"]
        )
        if account.connection_status != SocialAccount.ConnectionStatus.CONNECTED:
            return None
        if account.oauth_access_token != access_token:
            access_token = account.oauth_access_token
        elif not refresh_attempted and account.oauth_refresh_token:
            try:
                access_token = account.refresh_oauth_token(provider, enqueue_backfill=False)
            except Exception as exc:
                status, reason = _provider_failure_details(exc)
                logger.warning(
                    "YouTube inbox auth refresh failed for account %s: status=%s reason=%s",
                    account.id,
                    status,
                    reason,
                )
                if _refresh_grant_rejected(exc):
                    _queue_health_check(account)
                return None
        else:
            if refresh_failed is None:
                _queue_health_check(account)
            return None

        try:
            messages = provider.get_messages(access_token=access_token, **message_kwargs)
        except TokenExpiredError as exc:
            status, reason = _provider_failure_details(exc)
            logger.warning(
                "YouTube inbox token still rejected after retry for account %s: status=%s reason=%s",
                account.id,
                status,
                reason,
            )
            _queue_health_check(account)
            return None
        logger.info("YouTube inbox poll recovered for account %s", account.id)
        return messages

    @transaction.atomic
    def _upsert_message(self, account, msg, notify=True, related_post_id=None):
        """Create or update an inbox message, deduplicating by platform_message_id."""
        defaults = {
            "workspace": account.workspace,
            "sender_name": msg.sender_name,
            "sender_handle": msg.extra.get("sender_handle", msg.sender_id),
            "sender_avatar_url": msg.extra.get("sender_avatar_url", ""),
            "body": msg.text,
            "message_type": msg.message_type,
            "received_at": msg.timestamp,
            "extra": msg.extra,
        }
        if account.platform == "youtube":
            from apps.social_accounts.models import SocialAccount

            if (
                not SocialAccount.objects.select_for_update()
                .filter(pk=account.pk, youtube_data_generation=account.youtube_data_generation)
                .exists()
            ):
                return
            defaults["api_refreshed_at"] = timezone.now()
        if related_post_id:
            defaults["related_post_id"] = related_post_id

        legacy_id = _legacy_platform_message_id(account, msg.platform_message_id)
        if (
            legacy_id
            and not InboxMessage.objects.filter(
                social_account=account, platform_message_id=msg.platform_message_id
            ).exists()
        ):
            # Re-key the old row in place, so it is updated below rather than
            # duplicated, and keeps its replies, status and assignment.
            InboxMessage.objects.filter(social_account=account, platform_message_id=legacy_id).update(
                platform_message_id=msg.platform_message_id
            )

        obj, created = InboxMessage.objects.select_for_update().get_or_create(
            social_account=account,
            platform_message_id=msg.platform_message_id,
            defaults=defaults,
        )
        if not created:
            defaults["extra"] = {**(obj.extra or {}), **defaults["extra"]}
            if (obj.extra or {}).get("is_deleted"):
                defaults["body"] = ""
                defaults["extra"].update(is_deleted=True, attachments=[])
            for key, value in defaults.items():
                setattr(obj, key, value)
            obj.save(update_fields=list(defaults))
        if created:
            obj.sentiment = analyze_sentiment(obj.body)
            obj.save(update_fields=["sentiment"])
            inherit_dm_assignee(obj)
            queue_inbox_context(obj)
            if notify:
                self._notify_new_message(obj)

    def _notify_new_message(self, message):
        """Send notification for a new inbox message."""
        if message.assigned_to:
            users = [message.assigned_to]
        else:
            memberships = WorkspaceMembership.objects.filter(
                workspace=message.workspace,
                workspace_role__in=["owner", "manager"],
            ).select_related("user")
            users = [m.user for m in memberships]

        for user in users:
            notify(
                user=user,
                event_type=EventType.NEW_INBOX_MESSAGE,
                title=f"New {message.get_message_type_display()} from {message.sender_name}",
                body=message.body[:200],
                data={
                    "message_id": str(message.id),
                    "workspace_id": str(message.workspace_id),
                },
            )

    def check_sla(self):
        """Check for SLA-overdue messages and send notifications."""
        from datetime import timedelta

        configs = InboxSLAConfig.objects.filter(is_active=True).select_related("workspace")

        for config in configs:
            threshold = timezone.now() - timedelta(minutes=config.target_response_minutes)
            overdue_messages = InboxMessage.objects.filter(
                workspace=config.workspace,
                status__in=[InboxMessage.Status.UNREAD, InboxMessage.Status.OPEN],
                received_at__lte=threshold,
            ).exclude(extra__has_key="sla_notified")

            for message in overdue_messages:
                self._notify_sla_overdue(message, config)
                message.extra["sla_notified"] = True
                message.save(update_fields=["extra"])

    def _notify_sla_overdue(self, message, config):
        """Notify about an SLA-overdue message."""
        if message.assigned_to:
            users = [message.assigned_to]
        else:
            memberships = WorkspaceMembership.objects.filter(
                workspace=message.workspace,
                workspace_role__in=["owner", "manager"],
            ).select_related("user")
            users = [m.user for m in memberships]

        for user in users:
            notify(
                user=user,
                event_type=EventType.INBOX_SLA_OVERDUE,
                title=f"SLA overdue: {message.get_message_type_display()} from {message.sender_name}",
                body=f"Response target of {config.target_response_minutes} minutes exceeded.",
                data={
                    "message_id": str(message.id),
                    "workspace_id": str(message.workspace_id),
                },
            )


# How often the recurring inbox-sync cycle runs; registered on a repeating
# schedule by apps.inbox.apps.InboxConfig. Polling is the always-on baseline
# documented in architecture.md (webhooks, where configured, supplement it).
INBOX_SYNC_INTERVAL_SECONDS = 5 * 60  # every 5 minutes
# Queue priority of a sync someone opening the inbox waits on (default tasks: 0).
_OPEN_SYNC_PRIORITY = 10


def _open_sync_accounts(workspace_id, account_ids=None):
    accounts = SocialAccount.objects.filter(
        workspace_id=workspace_id,
        platform="youtube",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    if account_ids is not None:
        accounts = accounts.filter(pk__in=account_ids)
    return accounts


@background(schedule=0)
def sync_workspace_inbox_now(workspace_id: str, account_ids: list[str] | None = None, respect_cap: bool = False):
    """Poll this workspace's YouTube channels now, for someone opening the inbox.

    Routine polls of a quiet channel can be hours apart (``youtube_cadence``);
    this is what keeps that invisible. It skips a channel polled in the last
    ``INBOX_OPEN_SYNC_MIN_SECONDS`` and is not held by the daily inbox cap
    unless ``respect_cap``. ``account_ids`` limits it to the channels an API
    key may read.

    It advances one history walk (a first import or a deep sweep) per run:
    each run stamps the poll clock, and a workspace read more often than its
    routine interval would otherwise hold the routine cycle, which is where
    those walks advance, off for good.
    """
    engine = InboxSyncEngine()
    budget = [1]
    for account in _open_sync_accounts(workspace_id, account_ids).select_related("workspace"):
        try:
            engine._sync_account(
                account,
                budget=budget,
                min_poll_seconds=settings.INBOX_OPEN_SYNC_MIN_SECONDS,
                respect_cap=respect_cap,
            )
        except Exception:
            logger.exception("Inbox sync on open failed for account %s", account.id)


def request_inbox_sync(workspace_id, *, account_ids=None, respect_cap: bool = False) -> bool:
    """Queue ``sync_workspace_inbox_now`` when one of the workspace's channels is due.

    Called on opening the inbox in the web app, and on the first page of an
    API or MCP list, which pass the channels the key may read and
    ``respect_cap``: a script polling the list must not spend past the daily
    inbox share the way a person opening the page may. Checks first, so a
    read inside the floor costs one query and no task; a burst of reads
    queues one task, since ``remove_existing_tasks`` replaces the last.
    Returns whether it queued one.
    """
    try:
        ids = sorted(str(pk) for pk in account_ids) if account_ids is not None else None
        due = _open_sync_accounts(workspace_id, ids).exclude(
            inbox_last_polled_at__gt=timezone.now() - timedelta(seconds=settings.INBOX_OPEN_SYNC_MIN_SECONDS)
        )
        if not due.exists():
            return False
        # Ahead of queued routine work on the one general worker slot: someone
        # may be waiting on it (the web page reloads its list once it is done).
        sync_workspace_inbox_now(
            str(workspace_id), ids, respect_cap, priority=_OPEN_SYNC_PRIORITY, remove_existing_tasks=True
        )
        return True
    except Exception:
        logger.exception("Could not queue an inbox sync for workspace %s", workspace_id)
        return False


@background(schedule=0)
def fill_inbox_context(message_id: str):
    """Work out what a new inbox item answers, off the request path."""
    from .context import refresh

    message = InboxMessage.objects.select_related("social_account", "related_post").filter(pk=message_id).first()
    if message is not None:
        refresh(message, force=True)


def queue_inbox_context(message) -> None:
    """Queue ``fill_inbox_context`` once the new row is committed."""
    message_id = str(message.pk)
    transaction.on_commit(lambda: fill_inbox_context(message_id))


@background(schedule=0)
def run_inbox_sync_cycle():
    """Run one inbox cycle on the shared ``process_tasks`` worker (every deploy target).

    Delegates to ``InboxSyncEngine.run_cycle`` — the same entry point the
    ``run_inbox_sync`` management command uses — so the two never diverge.
    """
    InboxSyncEngine().run_cycle()
