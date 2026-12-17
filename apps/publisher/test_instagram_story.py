"""Publishing side of the Instagram Story choice.

The composer stores ``platform_extra["post_type"] = "story"``; the engine must
only honour it while exactly one image or video is attached, and must never
queue a first comment on a Story (Stories take no comments).
"""

from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.organizations.models import Organization
from apps.publisher.engine import PublishEngine
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.types import PostType


class StoryHintMatchesMediaTest(SimpleTestCase):
    def _resolve(self, media_count, first_media_type, platform="instagram"):
        return PublishEngine._resolve_post_type(
            platform=platform,
            platform_extra={"post_type": "story"},
            media_count=media_count,
            first_media_type=first_media_type,
        )

    def test_one_image_or_video_publishes_as_a_story(self):
        for media_type in ("image", "video"):
            for platform in ("instagram", "instagram_login"):
                with self.subTest(media_type=media_type, platform=platform):
                    self.assertEqual(self._resolve(1, media_type, platform), PostType.STORY)

    def test_a_stale_story_hint_with_two_attachments_falls_back_to_a_carousel(self):
        self.assertEqual(self._resolve(2, "image"), PostType.CAROUSEL)

    def test_a_stale_story_hint_without_media_is_ignored(self):
        self.assertEqual(self._resolve(0, None), PostType.TEXT)


class StoryFirstCommentTest(TestCase):
    def setUp(self):
        self.org = org = Organization.objects.create(name="Org")
        self.workspace = workspace = Workspace.objects.create(organization=org, name="WS")
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="instagram",
            account_platform_id="ig-1",
            account_name="IG",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.post = post = Post.objects.create(workspace=workspace, caption="hi", first_comment="Read more")
        self._attach("story.jpg", position=0)
        self.platform_post = PlatformPost.objects.create(
            post=post,
            social_account=account,
            status=PlatformPost.Status.PUBLISHED,
            platform_post_id="media-1",
            platform_extra={"post_type": "story"},
        )

    def _attach(self, filename, position):
        asset = MediaAsset.objects.create(
            organization=self.org,
            workspace=self.workspace,
            file=f"test/{filename}",
            filename=filename,
            media_type=MediaAsset.MediaType.IMAGE,
            mime_type="image/jpeg",
        )
        PostMedia.objects.create(post=self.post, media_asset=asset, position=position)

    def test_a_story_never_gets_a_first_comment(self):
        with patch("apps.publisher.engine._post_first_comment_task") as task:
            PublishEngine()._maybe_schedule_first_comment(self.platform_post)

        task.assert_not_called()

    def test_a_feed_post_on_the_same_account_still_does(self):
        self.platform_post.platform_extra = {}
        self.platform_post.save(update_fields=["platform_extra"])

        with patch("apps.publisher.engine._post_first_comment_task") as task:
            PublishEngine()._maybe_schedule_first_comment(self.platform_post)

        task.assert_called_once()

    def test_a_stale_story_hint_that_published_as_a_carousel_still_gets_one(self):
        """A second image added through the media endpoints, without a composer
        save to clear the hint, publishes a carousel (the engine drops the stale
        hint), and a carousel takes comments."""
        self._attach("second.jpg", position=1)

        with patch("apps.publisher.engine._post_first_comment_task") as task:
            PublishEngine()._maybe_schedule_first_comment(self.platform_post)

        task.assert_called_once()

    def test_a_published_story_gets_no_comment_after_a_second_attachment(self):
        """The media can change through an editable sibling while this row
        publishes. The recorded format, not a re-read of the attachments,
        decides: a Story that went out is still a Story."""
        self.platform_post.platform_extra = {"post_type": "story", "published_post_type": "story"}
        self.platform_post.save(update_fields=["platform_extra"])
        self._attach("second.jpg", position=1)

        with patch("apps.publisher.engine._post_first_comment_task") as task:
            PublishEngine()._maybe_schedule_first_comment(self.platform_post)

        task.assert_not_called()

    def test_a_recorded_feed_post_gets_its_comment_despite_a_story_hint(self):
        self.platform_post.platform_extra = {"post_type": "story", "published_post_type": "carousel"}
        self.platform_post.save(update_fields=["platform_extra"])

        with patch("apps.publisher.engine._post_first_comment_task") as task:
            PublishEngine()._maybe_schedule_first_comment(self.platform_post)

        task.assert_called_once()

    def test_a_successful_publish_records_the_dispatched_post_type(self):
        self.platform_post.status = PlatformPost.Status.PUBLISHING
        self.platform_post.platform_extra = {"post_type": "story"}
        self.platform_post.save(update_fields=["status", "platform_extra"])
        result = {"success": True, "platform_post_id": "media-2", "response": {"id": "media-2"}, "post_type": "story"}

        with patch.object(PublishEngine, "_dispatch_to_provider", return_value=result):
            PublishEngine()._publish_platform_post(self.platform_post)

        self.platform_post.refresh_from_db()
        self.assertEqual(self.platform_post.status, PlatformPost.Status.PUBLISHED)
        self.assertEqual(
            self.platform_post.platform_extra,
            {"post_type": "story", "id": "media-2", "published_post_type": "story"},
        )
