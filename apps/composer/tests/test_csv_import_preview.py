"""Tests for the CSV import preview and past-dated rows (#307)."""

from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class CSVImportPreviewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com",
            password="testpass123",
            tos_accepted_at=timezone.now(),
        )
        self.org = Organization.objects.create(name="Test Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="Test Workspace")
        OrgMembership.objects.create(
            user=self.user,
            organization=self.org,
            org_role=OrgMembership.OrgRole.OWNER,
        )
        WorkspaceMembership.objects.create(
            user=self.user,
            workspace=self.workspace,
            workspace_role=WorkspaceMembership.WorkspaceRole.OWNER,
        )
        self.client.force_login(self.user)

    def _upload(self, csv_text):
        url = reverse("composer:csv_upload", kwargs={"workspace_id": self.workspace.id})
        upload = SimpleUploadedFile("posts.csv", csv_text.encode(), content_type="text/csv")
        response = self.client.post(url, data={"csv_file": upload})
        self.assertEqual(response.status_code, 200)

    def _preview(self, platforms=False):
        url = reverse("composer:csv_preview", kwargs={"workspace_id": self.workspace.id})
        data = {"map_date": "0", "map_caption": "1"}
        if platforms:
            data["map_platforms"] = "2"
        return self.client.post(url, data=data)

    def _confirm(self):
        url = reverse("composer:csv_confirm_import", kwargs={"workspace_id": self.workspace.id})
        return self.client.post(url)

    def test_preview_lists_rows(self):
        future = (timezone.now() + timedelta(days=7)).date().isoformat()
        self._upload(f"date,caption\n{future},Hello\n")
        response = self._preview()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["valid_count"], 1)
        self.assertEqual(response.context["errors"], [])

    def test_preview_reports_past_dates(self):
        past = (timezone.now() - timedelta(days=30)).date().isoformat()
        future = (timezone.now() + timedelta(days=7)).date().isoformat()
        self._upload(f"date,caption\n{past},Old\n{future},New\n")
        response = self._preview()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["valid_count"], 1)
        self.assertEqual(len(response.context["errors"]), 1)
        self.assertIn("past", " ".join(response.context["errors"][0]["errors"]))

    def test_confirm_keeps_past_dated_rows_as_drafts(self):
        SocialAccount.objects.create(
            workspace=self.workspace,
            platform="bluesky",
            account_platform_id="bsky-1",
            account_name="Bluesky",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        past = (timezone.now() - timedelta(days=30)).date().isoformat()
        future = (timezone.now() + timedelta(days=7)).date().isoformat()
        self._upload(f"date,caption,platforms\n{past},Old,bluesky\n{future},New,bluesky\n")
        self.assertEqual(self._preview(platforms=True).status_code, 200)
        self.assertEqual(self._confirm().status_code, 200)
        old = Post.objects.get(caption="Old")
        new = Post.objects.get(caption="New")
        self.assertEqual(list(old.platform_posts.values_list("status", flat=True)), ["draft"])
        self.assertEqual(list(new.platform_posts.values_list("status", flat=True)), ["scheduled"])
