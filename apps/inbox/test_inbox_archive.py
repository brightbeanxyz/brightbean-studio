from datetime import timedelta

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.inbox.conversations import collapse_dm_conversations, filter_archive_view, sync_dm_thread_status
from apps.inbox.forms import BulkActionForm
from apps.inbox.models import InboxMessage
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class TestArchiveForm(SimpleTestCase):
    def test_restore_action_is_available(self):
        form = BulkActionForm({"message_ids": "00000000-0000-0000-0000-000000000001", "action": "restore"})
        self.assertTrue(form.is_valid(), form.errors)


class TestArchiveFolders(TestCase):
    @classmethod
    def setUpTestData(cls):
        organization = Organization.objects.create(name="Archive test")
        cls.workspace = Workspace.objects.create(organization=organization, name="Inbox")
        cls.other_workspace = Workspace.objects.create(organization=organization, name="Other inbox")
        cls.account = SocialAccount.objects.create(
            workspace=cls.workspace, platform="facebook", account_platform_id="page",
            account_name="Test page", connection_status=SocialAccount.ConnectionStatus.DISCONNECTED,
        )
        cls.now = timezone.now()

    def message(self, identifier, status, *, kind="comment", sender="customer", at=None):
        return InboxMessage.objects.create(
            workspace=self.workspace, social_account=self.account,
            platform_message_id=identifier, message_type=kind, sender_name="Example",
            sender_handle=sender, status=status, received_at=at or self.now,
        )

    def folder(self, archived=False):
        qs = InboxMessage.objects.for_workspace(self.workspace.pk)
        return set(collapse_dm_conversations(filter_archive_view(qs, self.workspace.pk, archived=archived))
                   .values_list("platform_message_id", flat=True))

    def test_comments_are_separated_and_restore(self):
        self.message("new", "unread")
        old = self.message("old", "archived")
        self.message("resolved", "resolved")
        self.assertEqual(self.folder(), {"new", "resolved"})
        self.assertEqual(self.folder(archived=True), {"old"})
        old.status = "open"
        old.save(update_fields=["status"])
        self.assertEqual(self.folder(), {"new", "old", "resolved"})
        self.assertEqual(self.folder(archived=True), set())

    def test_new_dm_reopens_archived_conversation(self):
        old = self.message("old-dm", "archived", kind="dm", at=self.now - timedelta(days=1))
        self.assertEqual(self.folder(archived=True), {"old-dm"})
        new = self.message("new-dm", "unread", kind="dm")
        self.assertEqual(self.folder(), {"new-dm"})
        self.assertEqual(self.folder(archived=True), set())
        sync_dm_thread_status(new, InboxMessage.Status.ARCHIVED)
        self.assertEqual(self.folder(), set())
        self.assertEqual(self.folder(archived=True), {"new-dm"})
        sync_dm_thread_status(new, InboxMessage.Status.OPEN)
        old.refresh_from_db()
        self.assertEqual(old.status, InboxMessage.Status.OPEN)
        self.assertEqual(self.folder(), {"new-dm"})
        self.assertEqual(self.folder(archived=True), set())
