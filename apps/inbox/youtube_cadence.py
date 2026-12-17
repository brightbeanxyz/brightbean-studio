"""How often each YouTube channel's comments are polled.

Every poll spends Data API units from one daily budget that all channels of the
deployment share with publishing, analytics and compliance checks. Most
channels never get a comment, and many belong to workspaces nobody opens, so a
single interval for everyone spends most of the budget where nothing happens.

``YouTubeCadence`` is built once per inbox cycle, from three grouped queries,
and answers per channel:

* how many comments it received in the last 30 days, which picks its tier in
  ``INBOX_YOUTUBE_POLL_TIERS``;
* whether its workspace was used in the last ``INBOX_WORKSPACE_UNUSED_DAYS``,
  in the web app (``Workspace.last_used_at``) or through the inbox API or MCP
  tools (``ApiKeyUsageHourly``); an unused one is polled daily;
* whether it published through Studio recently, which keeps it at least every
  ``INBOX_YOUTUBE_RECENT_PUBLISH_POLL_SECONDS`` (3 hours).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

_ACTIVITY_WINDOW = timedelta(days=30)

# The usage actions that mean someone read the inbox through the Agent API
# (``inbox.list``, ``inbox.read``, replies) or an MCP inbox tool.
_INBOX_API_ACTIONS = Q(action__startswith="inbox.") | Q(action__startswith="mcp.tools/call:", action__contains="inbox")


@dataclass
class YouTubeCadence:
    comment_counts: dict = field(default_factory=dict)
    used_workspace_ids: set = field(default_factory=set)
    recently_published_account_ids: set = field(default_factory=set)

    @classmethod
    def for_accounts(cls, accounts, now: datetime | None = None) -> YouTubeCadence:
        """Gather the signals for these accounts' YouTube channels in three queries."""
        from apps.api_keys.models import ApiKeyUsageHourly
        from apps.composer.models import PlatformPost
        from apps.workspaces.models import Workspace

        from .models import InboxMessage

        youtube = [account for account in accounts if account.platform == "youtube"]
        if not youtube:
            return cls()
        now = now or timezone.now()
        account_ids = [account.id for account in youtube]
        workspace_ids = {account.workspace_id for account in youtube}

        comment_counts = dict(
            InboxMessage.objects.filter(social_account_id__in=account_ids, received_at__gte=now - _ACTIVITY_WINDOW)
            .values("social_account_id")
            .annotate(n=Count("id"))
            .values_list("social_account_id", "n")
        )

        unused_after = now - timedelta(days=settings.INBOX_WORKSPACE_UNUSED_DAYS)
        used = set(
            Workspace.objects.filter(pk__in=workspace_ids, last_used_at__gte=unused_after).values_list("pk", flat=True)
        )
        used |= set(
            ApiKeyUsageHourly.objects.filter(
                _INBOX_API_ACTIONS,
                workspace_id__in=workspace_ids - used,
                hour_start__gte=unused_after,
                status_code__lt=400,
            )
            .values_list("workspace_id", flat=True)
            .distinct()
        )

        recent = set(
            PlatformPost.objects.filter(
                social_account_id__in=account_ids,
                published_at__gte=now - timedelta(hours=settings.INBOX_YOUTUBE_RECENT_PUBLISH_HOURS),
            )
            .values_list("social_account_id", flat=True)
            .distinct()
        )
        return cls(comment_counts=comment_counts, used_workspace_ids=used, recently_published_account_ids=recent)

    def workspace_used(self, account) -> bool:
        return account.workspace_id in self.used_workspace_ids

    def interval_seconds(self, account) -> int:
        """How long this channel waits between routine polls.

        A used workspace's channel partway through its first history import, a
        deep sweep or a capped routine poll keeps the floor until the walk ends:
        each poll advances it by a capped number of pages, and a tier of hours
        would stretch a first import over days.
        """
        floor = settings.INBOX_PLATFORM_MIN_POLL_SECONDS.get("youtube") or 0
        walking = (
            account.inbox_initial_backfill_cursor or account.inbox_deep_sweep_cursor or account.inbox_routine_cursor
        )
        if self.workspace_used(account) and walking:
            return floor
        if self.workspace_used(account):
            count = self.comment_counts.get(account.id, 0)
            interval = next(seconds for minimum, seconds in settings.INBOX_YOUTUBE_POLL_TIERS if count >= minimum)
        else:
            interval = settings.INBOX_YOUTUBE_UNUSED_POLL_SECONDS
        if account.id in self.recently_published_account_ids:
            interval = min(interval, settings.INBOX_YOUTUBE_RECENT_PUBLISH_POLL_SECONDS)
        return max(interval, floor)
