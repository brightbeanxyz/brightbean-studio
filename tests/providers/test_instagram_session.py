"""Unit tests for the instagrapi-backed InstagramSessionProvider."""

from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from providers.exceptions import APIError, InstagramLoginError, MessagingError, OAuthError, PublishError
from providers.instagram_session import InstagramSessionProvider
from providers.types import AuthType, MediaType, PostType, PublishContent


class TestInstagramSessionProvider(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = InstagramSessionProvider()
        self.session_token = json.dumps({"uuids": {"phone_id": "123"}, "authorization_data": {"ds_user_id": "99"}})

    def test_metadata(self) -> None:
        self.assertEqual(self.provider.platform_name, "Instagram")
        self.assertEqual(self.provider.auth_type, AuthType.SESSION)
        self.assertEqual(self.provider.max_caption_length, 2200)
        self.assertIn(PostType.IMAGE, self.provider.supported_post_types)
        self.assertIn(PostType.REEL, self.provider.supported_post_types)
        self.assertIn(PostType.CAROUSEL, self.provider.supported_post_types)
        self.assertIn(PostType.STORY, self.provider.supported_post_types)
        self.assertEqual(
            self.provider.supported_media_types, [MediaType.JPEG, MediaType.PNG, MediaType.MP4, MediaType.MOV]
        )
        self.assertEqual(self.provider.required_scopes, [])

    def test_revoke_token_logs_out_the_instagram_session(self) -> None:
        client = MagicMock()
        client.logout.return_value = True
        with patch.object(self.provider, "_get_client", return_value=client):
            self.assertTrue(self.provider.revoke_token(self.session_token))
        client.logout.assert_called_once_with()

    def test_oauth_methods_raise(self) -> None:
        with self.assertRaises(OAuthError):
            self.provider.get_auth_url("https://example.com/cb", "state")
        with self.assertRaises(OAuthError):
            self.provider.exchange_code("code", "https://example.com/cb")

    @patch("providers.instagram_session._import_instagrapi")
    def test_create_session(self, mock_import: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client.get_settings.return_value = {"uuids": {"phone_id": "abc"}}
        mock_import.return_value = SimpleNamespace(Client=MagicMock(return_value=mock_client))

        tokens = self.provider.create_session("myuser", "mypass", verification_code="123456")

        mock_client.login.assert_called_once_with("myuser", "mypass", verification_code="123456")
        self.assertEqual(json.loads(tokens.access_token), {"uuids": {"phone_id": "abc"}})
        self.assertEqual(tokens.token_type, "Session")

    @patch("providers.instagram_session._import_instagrapi")
    def test_login_errors_never_echo_password(self, mock_import: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client.login.side_effect = RuntimeError("request failed with password=secret-pass")
        mock_import.return_value = SimpleNamespace(Client=MagicMock(return_value=mock_client))
        with self.assertRaises(InstagramLoginError) as caught:
            self.provider.create_session("myuser", "secret-pass")
        self.assertEqual(caught.exception.code, "IG_LOGIN_UNKNOWN")
        self.assertIn("unrecognized reason", str(caught.exception))
        self.assertNotIn("secret-pass", str(caught.exception))
        self.assertNotIn("request failed", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    @patch("providers.instagram_session._import_instagrapi")
    def test_login_errors_are_classified_safely(self, mock_import: MagicMock) -> None:
        import instagrapi

        cases = [
            (instagrapi.exceptions.BadPassword, "IG_PASSWORD_REJECTED", "password"),
            (instagrapi.exceptions.BadCredentials, "IG_CREDENTIALS_REJECTED", "username/password"),
            (instagrapi.exceptions.UserNotFound, "IG_USERNAME_NOT_FOUND", "username"),
            (instagrapi.exceptions.TwoFactorRequired, "IG_2FA_REQUIRED", "two-factor"),
            (instagrapi.exceptions.ChallengeRequired, "IG_SECURITY_CHECKPOINT", "security check"),
            (instagrapi.exceptions.RateLimitError, "IG_RATE_LIMITED", "temporarily limiting"),
            (instagrapi.exceptions.ClientConnectionError, "IG_NETWORK_ERROR", "reach Instagram"),
        ]
        for error_type, expected_code, expected_text in cases:
            with self.subTest(error=error_type.__name__):
                mock_client = MagicMock()
                mock_client.login.side_effect = error_type("sensitive-payload")
                mock_import.return_value = SimpleNamespace(
                    Client=MagicMock(return_value=mock_client),
                    exceptions=instagrapi.exceptions,
                )
                with self.assertRaises(InstagramLoginError) as caught:
                    self.provider.create_session("myuser", "secret-pass")
                self.assertEqual(caught.exception.code, expected_code)
                self.assertIn(expected_text, str(caught.exception))
                self.assertNotIn("sensitive-payload", str(caught.exception))
                self.assertNotIn("secret-pass", str(caught.exception))

    @patch("providers.instagram_session._import_instagrapi")
    def test_get_profile(self, mock_import: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client.account_info.return_value = SimpleNamespace(
            pk=99,
            username="brightbean",
            full_name="BrightBean Studio",
            profile_pic_url="https://example.com/pic.jpg",
        )
        mock_import.return_value = SimpleNamespace(Client=MagicMock(return_value=mock_client))

        profile = self.provider.get_profile(self.session_token)

        self.assertEqual(profile.platform_id, "99")
        self.assertEqual(profile.handle, "brightbean")
        self.assertEqual(profile.name, "BrightBean Studio")
        self.assertEqual(profile.avatar_url, "https://example.com/pic.jpg")

    @patch("providers.instagram_session._import_instagrapi")
    def test_publish_image_and_reel(self, mock_import: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client.photo_upload.return_value = SimpleNamespace(pk=111, code="ABC123")
        mock_client.clip_upload.return_value = SimpleNamespace(pk=222, code="DEF456")
        mock_import.return_value = SimpleNamespace(Client=MagicMock(return_value=mock_client))

        res_img = self.provider.publish_post(
            self.session_token,
            PublishContent(post_type=PostType.IMAGE, text="Hello", media_files=["/tmp/a.jpg"]),
        )
        self.assertEqual(res_img.platform_post_id, "111")
        self.assertEqual(res_img.url, "https://www.instagram.com/p/ABC123/")

        res_reel = self.provider.publish_post(
            self.session_token,
            PublishContent(post_type=PostType.REEL, text="Reel", media_files=["/tmp/v.mp4"]),
        )
        self.assertEqual(res_reel.platform_post_id, "222")
        self.assertEqual(res_reel.url, "https://www.instagram.com/p/DEF456/")

    def test_publish_without_media_raises(self) -> None:
        with self.assertRaises(PublishError):
            self.provider.publish_post(self.session_token, PublishContent(post_type=PostType.IMAGE, text="No media"))

    @patch("providers.instagram_session.httpx.Client")
    def test_media_download_rejects_private_destination(self, http_client: MagicMock) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        content = PublishContent(post_type=PostType.IMAGE, media_urls=["http://127.0.0.1/private.png"])
        with TemporaryDirectory() as tmp, self.assertRaises(PublishError):
            self.provider._resolve_media_files(content, Path(tmp))
        http_client.assert_not_called()

    @patch("providers.instagram_session.httpx.Client")
    def test_media_download_rejects_oversized_content_length(self, http_client: MagicMock) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        response = MagicMock()
        response.headers = {"content-length": "104857601", "content-type": "image/jpeg"}
        manager = MagicMock()
        manager.__enter__.return_value = manager
        manager.stream.return_value.__enter__.return_value = response
        http_client.return_value = manager
        content = PublishContent(post_type=PostType.IMAGE, media_urls=["https://cdn.example/image.jpg"])
        with TemporaryDirectory() as tmp, self.assertRaises(PublishError):
            self.provider._resolve_media_files(content, Path(tmp))

    @patch("providers.instagram_session._import_instagrapi")
    def test_comments_and_metrics(self, mock_import: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client.media_comment.return_value = SimpleNamespace(pk=777)
        mock_client.account_info.return_value = SimpleNamespace(
            pk=99, follower_count=500, following_count=100, media_count=42
        )
        mock_client.media_comments.return_value = [SimpleNamespace(pk=777, text="First!", user=SimpleNamespace(pk=99))]
        mock_client.media_info.return_value = SimpleNamespace(like_count=10, comment_count=2, view_count=100)
        mock_import.return_value = SimpleNamespace(Client=MagicMock(return_value=mock_client))

        c = self.provider.publish_comment(self.session_token, "111", "First!")
        self.assertEqual(c.platform_comment_id, "777")
        self.assertEqual(self.provider.find_own_comment(self.session_token, "111", "First!"), "777")

        pm = self.provider.get_post_metrics(self.session_token, "111")
        self.assertEqual(pm.likes, 10)
        self.assertEqual(pm.comments, 2)
        self.assertEqual(pm.impressions, 100)

        am = self.provider.get_account_metrics(self.session_token, (datetime.now(UTC), datetime.now(UTC)))
        self.assertEqual(am.followers, 500)
        self.assertEqual(am.extra["following"], 100)
        self.assertEqual(am.extra["posts_count"], 42)

    @patch("providers.instagram_session._import_instagrapi")
    def test_messages_and_replies(self, mock_import: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client.direct_threads_chunk.return_value = (
            [
                SimpleNamespace(
                    id="t1",
                    users=[SimpleNamespace(pk=55, username="alice")],
                    messages=[SimpleNamespace(id="m1", user_id=55, text="Hi", timestamp=datetime.now(UTC))],
                )
            ],
            None,
        )
        mock_client.account_info.return_value = SimpleNamespace(pk=99)
        mock_client.user_medias.return_value = []
        mock_client.direct_send.return_value = SimpleNamespace(id="m2")
        mock_client.media_comment.return_value = SimpleNamespace(pk="c2")
        mock_import.return_value = SimpleNamespace(Client=MagicMock(return_value=mock_client))

        msgs = self.provider.get_messages(self.session_token)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].sender_name, "alice")
        self.assertEqual(msgs[0].message_type, "dm")

        dm_reply = self.provider.reply_to_message(
            self.session_token, "m1", "Hey!", extra={"thread_id": "t1"}, human_agent=True
        )
        self.assertEqual(dm_reply.platform_message_id, "m2")

        c_reply = self.provider.reply_to_comment(self.session_token, "c1", "Thanks!", extra={"media_id": "111"})
        self.assertEqual(c_reply.platform_message_id, "c2")

        with self.assertRaises(MessagingError):
            self.provider.reply_to_comment(self.session_token, "c1", "Thanks!", extra={})

    @patch("providers.instagram_session._import_instagrapi")
    def test_inbox_uses_persisted_private_api_cursor(self, mock_import: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client.direct_threads_chunk.return_value = ([], "cursor-next")
        mock_client.account_info.return_value = SimpleNamespace(pk=99)
        mock_client.user_medias.return_value = []
        mock_import.return_value = SimpleNamespace(Client=MagicMock(return_value=mock_client))
        provider = InstagramSessionProvider({"instagram_dm_poll_state": {"thread_cursor": "cursor-old"}})
        batch = provider.get_messages(self.session_token)
        mock_client.direct_threads_chunk.assert_called_once_with(cursor="cursor-old")
        self.assertEqual(batch.poll_state, {"thread_cursor": "cursor-next"})

    @patch("providers.instagram_session._import_instagrapi")
    def test_inbox_preserves_cursor_if_one_source_fails(self, mock_import: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client.direct_threads_chunk.side_effect = RuntimeError("network down")
        mock_client.account_info.return_value = SimpleNamespace(pk=99)
        mock_client.user_medias.return_value = []
        mock_import.return_value = SimpleNamespace(Client=MagicMock(return_value=mock_client))
        provider = InstagramSessionProvider({"instagram_dm_poll_state": {"thread_cursor": "cursor-old"}})
        batch = provider.get_messages(self.session_token)
        self.assertIsNone(batch.poll_state)

    @patch("providers.instagram_session._import_instagrapi")
    def test_inbox_raises_when_all_sources_fail(self, mock_import: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client.direct_threads_chunk.side_effect = RuntimeError("network down")
        mock_client.account_info.side_effect = RuntimeError("network down")
        mock_import.return_value = SimpleNamespace(Client=MagicMock(return_value=mock_client))
        with self.assertRaises(APIError):
            self.provider.get_messages(self.session_token)

    def test_webhooks_disabled(self) -> None:
        self.assertFalse(self.provider.webhooks_supported)
        self.assertFalse(self.provider.subscribe_webhooks(self.session_token, "99"))
        self.assertFalse(self.provider.unsubscribe_webhooks(self.session_token, "99"))
