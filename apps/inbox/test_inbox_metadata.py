from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.inbox.reply_policy import reply_eligibility, verified_timestamp
from apps.inbox.tasks import _related_post_key
from providers.meta_messaging import resolve_recipient_id


class InboxMetadataTests(SimpleTestCase):
    def test_malformed_metadata(self):
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        for malformed in (None, "", "text", [], [1], True, 5):
            with self.subTest(malformed=malformed):
                self.assertEqual(resolve_recipient_id(malformed), "")
                self.assertIsNone(verified_timestamp(malformed, now))
                self.assertEqual(_related_post_key(malformed), "")
        for malformed in ({"sender": {"id": []}}, {"sender": True}, {"sender_id": {"bad": "id"}}):
            self.assertEqual(resolve_recipient_id(malformed), "")
        self.assertEqual(resolve_recipient_id({"sender": {"id": "123"}}), "123")
        self.assertEqual(_related_post_key({"post_id": "abc"}), "abc")

    def test_text_dm_payload_does_not_crash_or_bypass_reply_window(self):
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        account = SimpleNamespace(platform="facebook", needs_reconnect=False, oauth_access_token="test",
                                  instagram_dm_permission_request_disabled=False, messaging_access=True,
                                  missing_scopes=[], account_platform_id="page", webhook_target_id="page")
        message = SimpleNamespace(social_account=account, message_type="dm", extra={"message": "text"},
                                  sender_handle="customer", pk="sample")
        with patch("apps.inbox.reply_policy.InboxMessage.objects") as objects:
            candidates = objects.filter.return_value.filter.return_value.filter.return_value.values
            candidates.return_value = [{"extra": "legacy", "received_at": now},
                                       {"extra": {"message": "text"}, "received_at": now}]
            self.assertFalse(reply_eligibility(message, now=now)["can_send"])
            candidates.return_value = [{"extra": {"message": "text", "platform_timestamp": now.isoformat()},
                                        "received_at": now}]
            self.assertTrue(reply_eligibility(message, now=now)["can_send"])
            candidates.return_value = [{"extra": {"message": {"is_deleted": True}, "platform_timestamp": now.isoformat()},
                                        "received_at": now}]
            self.assertFalse(reply_eligibility(message, now=now)["can_send"])
