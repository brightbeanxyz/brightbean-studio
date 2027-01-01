from django.test import SimpleTestCase

from apps.inbox.models import InboxMessage


class AttachmentPayloadTests(SimpleTestCase):
    def test_plain_text_comment_and_non_mapping_metadata(self):
        for extra in ({"message": "Plain Facebook comment"}, {"message": None},
                      {"message": [1]}, {"message": 42}, {}, None, "legacy", []):
            with self.subTest(extra=extra):
                self.assertEqual(InboxMessage(extra=extra).attachments, [])

    def test_top_level_attachments_win_even_when_message_is_text(self):
        photo = {"type": "image", "payload": {"url": "https://example.com/photo.png"}}
        self.assertEqual(
            InboxMessage(extra={"message": "Comment", "attachments": [photo]}).attachments,
            [{"type": "image", "url": "https://example.com/photo.png"}],
        )
        self.assertEqual(InboxMessage(extra={
            "attachments": [], "message": {"attachments": [photo]},
        }).attachments, [])

    def test_nested_media_and_unsafe_urls(self):
        photo = {"type": "image", "payload": {"url": "https://example.com/photo.png"}}
        unsafe = {"type": "image", "payload": {"url": "javascript:alert(1)"}}
        self.assertEqual(InboxMessage(extra={"message": {"attachments": {"data": [photo, unsafe]}}}).attachments,
                         [{"type": "image", "url": "https://example.com/photo.png"},
                          {"type": "image", "url": ""}])
