from uuid import UUID

import httpx
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.inbox.boxapi import PLATFORM, request_boxapi
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import MessagingError


class Command(BaseCommand):
    help = "Connect one authorized BoxAPI Instagram account to a Brightbean workspace."

    def add_arguments(self, parser):
        parser.add_argument("workspace_id", type=UUID)
        parser.add_argument("--account", type=UUID, help="BoxAPI account UUID when several pages are authorized.")

    def handle(self, *args, **options):
        workspace = Workspace.objects.filter(pk=options["workspace_id"], is_archived=False).first()
        if not workspace:
            raise CommandError("Active workspace not found.")
        accounts = []
        page = 1
        while True:
            try:
                result = request_boxapi("GET", "/service/accounts", params={"page": page})
            except (MessagingError, httpx.HTTPError) as exc:
                raise CommandError("Unable to verify accounts with BoxAPI.") from exc
            rows = result.get("data")
            if not isinstance(rows, list):
                raise CommandError("BoxAPI returned an invalid account list.")
            accounts.extend(row for row in rows if isinstance(row, dict) and row.get("is_active") is True)
            last_page = (result.get("pagination") or {}).get("last_page", page)
            if not isinstance(last_page, int) or page >= last_page:
                break
            page += 1

        selected = options["account"]
        if selected:
            accounts = [row for row in accounts if row.get("id") == str(selected)]
        if len(accounts) != 1:
            raise CommandError("Authorize one active page in BoxAPI or choose it with --account UUID.")

        page_info = accounts[0]
        try:
            account_id = str(UUID(page_info["id"]))
            expires_at = parse_datetime(page_info["expires_at"]) if page_info.get("expires_at") else None
        except (KeyError, ValueError, TypeError) as exc:
            raise CommandError("BoxAPI returned invalid account details.") from exc
        if expires_at and (timezone.is_naive(expires_at) or expires_at <= timezone.now()):
            raise CommandError("Reauthorize the Instagram account in BoxAPI before connecting it.")
        username = str(page_info.get("username") or "")[:255]
        SocialAccount.objects.update_or_create(
            workspace=workspace,
            platform=PLATFORM,
            account_platform_id=account_id,
            defaults={
                "account_name": username or "Instagram (BoxAPI)",
                "account_handle": username,
                "webhook_target_id": str(page_info.get("instagram_user_id") or "")[:255],
                "connection_status": SocialAccount.ConnectionStatus.CONNECTED,
                "token_expires_at": expires_at,
            },
        )
        self.stdout.write(self.style.SUCCESS("BoxAPI Instagram account connected to the workspace."))
