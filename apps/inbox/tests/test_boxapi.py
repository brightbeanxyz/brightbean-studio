import hashlib
import hmac
import json
import time
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from apps.inbox.models import InboxMessage, InboxReply
from apps.inbox.services import send_reply
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

from apps.inbox.boxapi import request_boxapi


@override_settings(BOXAPI_API_KEY="test-key", BOXAPI_WEBHOOK_SECRET="test-secret")
class BoxAPITests(SimpleTestCase):
    def test_signed_delivery_uses_the_original_json_bytes(self):
        body = json.dumps({"event_type": "unhandled"}, indent=2).encode()
        stamp = str(int(time.time()))
        digest = hmac.new(b"test-secret", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        headers = {"X-BoxApi-Timestamp": stamp, "X-BoxApi-Signature": "sha256=" + digest}
        self.assertEqual(self.client.post("/webhooks/boxapi/", body, "application/json", headers=headers).status_code, 204)
        self.assertEqual(self.client.post("/webhooks/boxapi/", body + b" ", "application/json", headers=headers).status_code, 401)

    @patch("apps.inbox.boxapi.httpx.request")
    def test_account_listing_uses_provider_api(self, request):
        request.return_value.is_success = True
        request.return_value.json.return_value = {"success": True, "data": []}
        self.assertEqual(request_boxapi("GET", "/service/accounts")["data"], [])
        self.assertEqual(request.call_args.args[1], "https://api.sendbox.chat/api/v1/service/accounts")
        self.assertEqual(request.call_args.kwargs["headers"]["X-Api-Key"], "test-key")


@override_settings(BOXAPI_API_KEY="test-key", BOXAPI_WEBHOOK_SECRET="test-secret")
class BoxAPIInboxTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name="Inbox", organization=Organization.objects.create(name="Team")
        )
        self.account = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="instagram_boxapi",
            account_platform_id="019fa305-e758-7115-9c7d-d1ecf7017896",
            account_name="Test Instagram",
            webhook_target_id="business",
        )

    def deliver(self, event_type, data, event_id="event-1"):
        body = json.dumps(
            {"event_id": event_id, "event_type": event_type, "account_id": self.account.account_platform_id, "data": data}
        ).encode()
        timestamp = str(int(time.time()))
        signature = hmac.new(b"test-secret", timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        response = self.client.post(
            "/webhooks/boxapi/", body, "application/json",
            headers={"X-BoxApi-Timestamp": timestamp, "X-BoxApi-Signature": "sha256=" + signature},
        )
        self.assertEqual(response.status_code, 204)

    @patch("apps.inbox.boxapi.request_boxapi")
    def test_direct_message_is_deduplicated_and_reply_uses_original_sender(self, request):
        data = {
            "sender": {"id": "customer"},
            "recipient": {"id": "business"},
            "timestamp": int(time.time() * 1000),
            "message": {"mid": "dm-1", "text": "Question"},
        }
        self.deliver("messaging", {"messaging": [data]})
        self.deliver("messaging", data)
        message = InboxMessage.objects.get(workspace=self.workspace, platform_message_id="dm-1")
        request.return_value = {"success": True, "data": {"message_id": "dm-2"}}
        reply = send_reply(message=message, body="Answer")
        self.assertEqual(reply.status, InboxReply.Status.SENT)
        request.assert_called_once_with(
            "POST", "/service/actions/send_message",
            json={"account_id": self.account.account_platform_id, "recipient_id": "customer", "message": "Answer"},
        )

    @patch("apps.inbox.boxapi.request_boxapi")
    def test_comment_reply_uses_comment_id(self, request):
        self.deliver("comments", {"id": "comment-1", "from": {"id": "customer"}, "text": "Question"})
        request.return_value = {"success": True, "data": {"id": "comment-2"}}
        reply = send_reply(message=InboxMessage.objects.get(platform_message_id="comment-1"), body="Answer")
        self.assertEqual(reply.platform_reply_id, "comment-2")
        request.assert_called_once_with(
            "POST", "/service/actions/reply_comment",
            json={"account_id": self.account.account_platform_id, "comment_id": "comment-1", "message": "Answer"},
        )

    @patch("apps.inbox.boxapi.request_boxapi")
    def test_queued_reply_is_only_sent_after_matching_webhook(self, request):
        self.deliver("comments", {"id": "comment-3", "from": {"id": "customer"}, "text": "Question"})
        request.return_value = {"success": True, "data": {"accepted": True, "event_id": "reply-event"}}
        reply = send_reply(message=InboxMessage.objects.get(platform_message_id="comment-3"), body="Answer")
        self.assertEqual(reply.status, InboxReply.Status.QUEUED)
        self.assertIsNone(reply.sent_at)
        event = {"success": True, "result": {"id": "comment-4"}}
        self.deliver("action.reply_comment", event, event_id="reply-event")
        self.deliver("action.reply_comment", event, event_id="reply-event")
        reply.refresh_from_db()
        self.assertEqual(reply.status, InboxReply.Status.SENT)
        self.assertEqual(reply.platform_reply_id, "comment-4")
