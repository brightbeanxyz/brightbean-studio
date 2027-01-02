"""Management command to backfill historical inbox messages."""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.common import quota
from apps.inbox.tasks import InboxSyncEngine, _related_post_key, resolve_related_posts, youtube_message_kwargs
from apps.social_accounts.models import SocialAccount
from providers import get_provider

# Providers whose routine poll reads only an account's latest posts and whose
# ``deep`` walks every post, so a backfill finds a comment in the window on an
# older post too.
_POST_WALK_PLATFORMS = ("linkedin_personal", "linkedin_company")


class Command(BaseCommand):
    help = "Backfill historical inbox messages for connected accounts."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=7,
            help="Number of days to backfill (default: 7).",
        )
        parser.add_argument(
            "--platform",
            type=str,
            default=None,
            help="Only backfill a specific platform (e.g., youtube, linkedin, tiktok).",
        )
        parser.add_argument(
            "--account-id",
            type=str,
            default=None,
            help="Only backfill a specific account by UUID.",
        )

    def handle(self, *args, **options):
        days = options["days"]
        platform_filter = options["platform"]
        account_id = options["account_id"]
        since = timezone.now() - timedelta(days=days)
        engine = InboxSyncEngine()

        accounts = SocialAccount.objects.filter(
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        ).select_related("workspace")

        if platform_filter:
            accounts = accounts.filter(platform=platform_filter)
        if account_id:
            accounts = accounts.filter(id=account_id)

        self.stdout.write(f"Backfilling {days} days of messages for {accounts.count()} account(s)...")

        from apps.publisher.engine import _resolve_publish_credentials

        for account in accounts:
            try:
                provider = get_provider(account.platform, _resolve_publish_credentials(account))
                # Explicit history seeding is the one caller that must not
                # stop early: the routine poll's cutoff and its 5-page cap exist
                # to protect a daily budget across hundreds of automatic polls,
                # and applying them to a deliberate one-off would silently seed
                # a fraction of the requested window. Providers without a deep
                # walk ignore the flag.
                count = 0
                page_token = None
                if account.platform == "youtube":
                    base_kwargs = youtube_message_kwargs(account, since=since, deep=True, skip_stored_replies=False)
                elif account.platform in _POST_WALK_PLATFORMS:
                    base_kwargs = {"since": since, "deep": True}
                else:
                    base_kwargs = {"since": since}
                while True:
                    kwargs = dict(base_kwargs)
                    if page_token:
                        kwargs["page_token"] = page_token
                    with quota.booked_spend(account.platform, provider, "backfill"):
                        messages = provider.get_messages(access_token=account.oauth_access_token, **kwargs)
                    related_posts = resolve_related_posts(account, messages)
                    for msg in messages:
                        # Backfill is explicit history seeding — never notify.
                        engine._upsert_message(
                            account,
                            msg,
                            notify=False,
                            related_post_id=related_posts.get(_related_post_key(msg.extra)),
                        )
                        count += 1
                    page_token = getattr(messages, "next_page_token", None)
                    if not page_token:
                        break
                self.stdout.write(self.style.SUCCESS(f"  {account.platform}/{account.account_name}: {count} messages"))
            except NotImplementedError:
                self.stdout.write(f"  {account.platform}/{account.account_name}: skipped (not supported)")
            except Exception as e:
                self.stderr.write(f"  {account.platform}/{account.account_name}: ERROR - {e}")

        self.stdout.write(self.style.SUCCESS("Backfill complete."))
