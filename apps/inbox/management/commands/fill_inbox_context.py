"""Fill in what existing inbox items answer.

New items get it as they arrive; this catches up the ones already held.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.inbox.context import refresh
from apps.inbox.models import InboxMessage


class Command(BaseCommand):
    help = "Work out the post, parent comment, story or shared post each recent inbox item answers."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=90, help="Only items received in the last N days (0 for all).")
        parser.add_argument("--force", action="store_true", help="Redo items that already have it.")

    def handle(self, *args, days, force, **options):
        messages = InboxMessage.objects.select_related("social_account", "related_post").order_by("-received_at")
        if days:
            messages = messages.filter(received_at__gte=timezone.now() - timedelta(days=days))
        done = with_items = 0
        for message in messages.iterator(chunk_size=50):
            items = refresh(message, force=force)
            done += 1
            with_items += bool(items)
        self.stdout.write(f"Inbox context: {done} items checked, {with_items} with something to show.")
