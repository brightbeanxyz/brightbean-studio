"""Per-platform media: one post, different images/videos per account.

A cross-post can give an account its own media (``PlatformPost.platform_specific_media``),
e.g. a 4:5 image for Instagram while Facebook publishes the post's 1:1. These
tests pin every place that decides what a platform publishes: the stored value,
the composer save, the scheduling gates, the preview and the publisher.
"""

import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post, PostMedia, normalize_media_ids, resolve_media_assets
from apps.composer.services import (
    media_change_blocker,
    platform_post_media_types,
    require_publishable,
)
from apps.composer.views import _preview_media_item, _validate_required_media
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.publisher.engine import PublishEngine
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.types import AuthType, PostType, PublishResult


class PlatformMediaTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com",
            password="testpass123",
            tos_accepted_at=timezone.now(),
        )
        self.org = Organization.objects.create(name="Test Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="Test Workspace")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        WorkspaceMembership.objects.create(
            user=self.user,
            workspace=self.workspace,
            workspace_role=WorkspaceMembership.WorkspaceRole.OWNER,
        )
        self.client.force_login(self.user)

        self.facebook = self._account("facebook", "fb-1", "Page")
        self.instagram = self._account("instagram", "ig-1", "Insta")
        self.tiktok = self._account("tiktok", "tt-1", "Creator")

        self.post = Post.objects.create(workspace=self.workspace, author=self.user, caption="hello")
        self.square = self._asset("square.jpg", width=1080, height=1080)
        PostMedia.objects.create(post=self.post, media_asset=self.square, position=0)
        self.portrait = self._asset("portrait.jpg", width=1080, height=1350)
        self.fb_pp = PlatformPost.objects.create(post=self.post, social_account=self.facebook)
        self.ig_pp = PlatformPost.objects.create(post=self.post, social_account=self.instagram)

    def _account(self, platform, platform_id, name):
        return SocialAccount.objects.create(
            workspace=self.workspace,
            platform=platform,
            account_platform_id=platform_id,
            account_name=name,
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

    def _asset(self, filename, *, media_type=MediaAsset.MediaType.IMAGE, workspace=None, shared=False, **dims):
        return MediaAsset.objects.create(
            organization=self.org,
            workspace=None if shared else (workspace or self.workspace),
            uploaded_by=self.user,
            file=f"test/{filename}",
            filename=filename,
            media_type=media_type,
            mime_type="video/mp4" if media_type == MediaAsset.MediaType.VIDEO else "image/jpeg",
            **dims,
        )


class MediaIdHelpersTests(PlatformMediaTestBase):
    def test_normalize_keeps_order_drops_junk_and_duplicates(self):
        a, b = str(self.square.id), str(self.portrait.id)
        assert normalize_media_ids([b, "not-a-uuid", a, b, None, 42]) == [b, a]
        assert normalize_media_ids(f" {a} ,{b},,") == [a, b]
        assert normalize_media_ids(None) == []
        assert normalize_media_ids({"id": a}) == []

    def test_resolve_limits_to_workspace_and_shared_library(self):
        other_ws = Workspace.objects.create(organization=self.org, name="Other")
        foreign = self._asset("foreign.jpg", workspace=other_ws)
        shared = self._asset("shared.jpg", shared=True)
        other_org = Organization.objects.create(name="Other Org")
        other_org_asset = MediaAsset.objects.create(
            organization=other_org,
            workspace=Workspace.objects.create(organization=other_org, name="X"),
            file="test/x.jpg",
            filename="x.jpg",
            media_type="image",
        )
        ids = [self.portrait.id, foreign.id, shared.id, other_org_asset.id]
        assert resolve_media_assets(ids, self.workspace) == [self.portrait, shared]


class EffectiveMediaTests(PlatformMediaTestBase):
    def test_no_override_publishes_post_media(self):
        assert self.ig_pp.has_media_override is False
        assert self.ig_pp.effective_media_assets() == [self.square]

    def test_override_replaces_post_media_in_order(self):
        second = self._asset("second.jpg")
        self.ig_pp.platform_specific_media = [str(second.id), str(self.portrait.id)]
        self.ig_pp.save()
        assert self.ig_pp.effective_media_assets() == [second, self.portrait]
        # The sibling keeps the post's media.
        assert self.fb_pp.effective_media_assets() == [self.square]

    def test_empty_or_malformed_override_falls_back_to_post_media(self):
        for stored in ([], None, ["garbage"], "oops"):
            self.ig_pp.platform_specific_media = stored
            assert self.ig_pp.effective_media_assets() == [self.square], stored


class ComposerSaveTests(PlatformMediaTestBase):
    def setUp(self):
        super().setUp()
        self.save_url = reverse(
            "composer:save_post_edit",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id},
        )

    def _payload(self, **extra):
        payload = {
            "action": "save_draft",
            "title": "",
            "caption": "hello",
            "tags": "",
            "selected_accounts": f"{self.facebook.id},{self.instagram.id}",
        }
        payload.update(extra)
        return payload

    def test_save_stores_override_for_one_account_only(self):
        other_ws = Workspace.objects.create(organization=self.org, name="Other")
        foreign = self._asset("foreign.jpg", workspace=other_ws)
        response = self.client.post(
            self.save_url,
            self._payload(
                **{
                    f"override_media_panel_{self.facebook.id}": "1",
                    f"override_media_{self.facebook.id}": "",
                    f"override_media_panel_{self.instagram.id}": "1",
                    f"override_media_{self.instagram.id}": f"{self.portrait.id},{foreign.id}",
                }
            ),
        )
        assert response.status_code in (200, 302), response.content[:300]
        self.ig_pp.refresh_from_db()
        self.fb_pp.refresh_from_db()
        # The other workspace's asset never reaches the row.
        assert self.ig_pp.platform_specific_media == [str(self.portrait.id)]
        assert self.fb_pp.platform_specific_media is None

    def test_empty_panel_clears_a_stored_override(self):
        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save()
        self.client.post(
            self.save_url,
            self._payload(**{f"override_media_panel_{self.instagram.id}": "1"}),
        )
        self.ig_pp.refresh_from_db()
        assert self.ig_pp.platform_specific_media is None

    def test_save_without_the_panel_leaves_a_stored_override_alone(self):
        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save()
        self.client.post(self.save_url, self._payload())
        self.ig_pp.refresh_from_db()
        assert self.ig_pp.platform_specific_media == [str(self.portrait.id)]

    def test_published_sibling_keeps_the_media_it_sent(self):
        """A save while one channel is already published must not rewrite that
        channel's override; the still-editable sibling saves as usual."""
        self.fb_pp.platform_specific_media = [str(self.square.id)]
        self.fb_pp.status = PlatformPost.Status.PUBLISHED
        self.fb_pp.save()
        response = self.client.post(
            self.save_url,
            self._payload(
                **{
                    f"override_media_panel_{self.facebook.id}": "1",
                    f"override_media_{self.facebook.id}": str(self.portrait.id),
                    f"override_media_panel_{self.instagram.id}": "1",
                    f"override_media_{self.instagram.id}": str(self.portrait.id),
                }
            ),
        )
        assert response.status_code in (200, 302), response.content[:300]
        self.fb_pp.refresh_from_db()
        self.ig_pp.refresh_from_db()
        assert self.fb_pp.platform_specific_media == [str(self.square.id)]
        assert self.ig_pp.platform_specific_media == [str(self.portrait.id)]

    def test_reopened_post_carries_its_saved_overrides(self):
        """Regression: the composer used to open every override panel empty, so
        saving a reopened post silently erased its per-platform caption."""
        self.ig_pp.platform_specific_caption = "Instagram-only caption"
        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save()
        response = self.client.get(
            reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id})
        )
        assert response.status_code == 200
        overrides = response.context["platform_overrides"]
        assert set(overrides) == {str(self.instagram.id)}
        assert overrides[str(self.instagram.id)]["caption"] == "Instagram-only caption"
        assert [m["id"] for m in overrides[str(self.instagram.id)]["media"]] == [str(self.portrait.id)]
        assert '<script id="composer-platform-overrides" type="application/json">' in response.content.decode()


class SchedulingGateTests(PlatformMediaTestBase):
    """TikTok only publishes video: its gate must look at TikTok's own media."""

    def setUp(self):
        super().setUp()
        self.video = self._asset("clip.mp4", media_type=MediaAsset.MediaType.VIDEO, width=1080, height=1920)
        self.tt_pp = PlatformPost.objects.create(post=self.post, social_account=self.tiktok)

    def test_override_video_satisfies_video_only_platform(self):
        with self.assertRaises(ValueError):
            require_publishable(self.tt_pp)  # the post itself only has an image
        self.tt_pp.platform_specific_media = [str(self.video.id)]
        self.tt_pp.save()
        assert platform_post_media_types(self.tt_pp) == {"video"}
        require_publishable(self.tt_pp)

    def test_override_image_blocks_video_only_platform_even_with_post_video(self):
        PostMedia.objects.create(post=self.post, media_asset=self.video, position=1)
        require_publishable(self.tt_pp)
        self.tt_pp.platform_specific_media = [str(self.portrait.id)]
        self.tt_pp.save()
        with self.assertRaises(ValueError):
            require_publishable(self.tt_pp)
        # The bulk path passes the post's answer; the override still wins.
        with self.assertRaises(ValueError):
            require_publishable(self.tt_pp, media_types={"image", "video"})

    def test_removing_post_media_does_not_strand_a_row_with_its_own_media(self):
        self.tt_pp.platform_specific_media = [str(self.video.id)]
        self.tt_pp.status = PlatformPost.Status.SCHEDULED
        self.tt_pp.save()
        assert media_change_blocker(self.post, media_types_after=set()) == ""

    def test_composer_schedule_check_reads_the_submitted_override(self):
        factory = RequestFactory()

        def check(**fields):
            request = factory.post(
                "/",
                {"action": "schedule", "selected_accounts": str(self.tiktok.id), **fields},
            )
            request.session = {}
            return _validate_required_media(request, self.post, self.workspace, "schedule")

        assert check() is not None  # image-only post, no override
        assert (
            check(
                **{
                    f"override_media_panel_{self.tiktok.id}": "1",
                    f"override_media_{self.tiktok.id}": str(self.video.id),
                }
            )
            is None
        )
        # A stored override counts when the form has no panel for it.
        self.tt_pp.platform_specific_media = [str(self.video.id)]
        self.tt_pp.save()
        assert check() is None


class PreviewTests(PlatformMediaTestBase):
    def test_each_card_shows_its_own_media(self):
        response = self.client.post(
            reverse("composer:preview", kwargs={"workspace_id": self.workspace.id}),
            {
                "caption": "hello",
                "selected_accounts": f"{self.facebook.id},{self.instagram.id}",
                "_autosave_post_id": str(self.post.id),
                f"override_media_panel_{self.instagram.id}": "1",
                f"override_media_{self.instagram.id}": str(self.portrait.id),
            },
        )
        assert response.status_code == 200
        previews = {str(p["account"].id): p for p in response.context["previews"]}
        fb, ig = previews[str(self.facebook.id)], previews[str(self.instagram.id)]
        assert [m["filename"] for m in fb["media_items"]] == ["square.jpg"]
        assert [m["filename"] for m in ig["media_items"]] == ["portrait.jpg"]
        assert ig["has_media_override"] and not fb["has_media_override"]
        # Instagram shows the 4:5 image at 4:5 rather than squared off.
        assert ig["media_items"][0]["ig_aspect"] == "0.8000"
        assert "Own media" in response.content.decode()


class OverrideEndpointsTests(PlatformMediaTestBase):
    def test_picker_lists_images_and_videos(self):
        self._asset("clip.mp4", media_type=MediaAsset.MediaType.VIDEO)
        response = self.client.get(
            reverse("composer:override_media_picker", kwargs={"workspace_id": self.workspace.id})
        )
        body = response.content.decode()
        assert response.status_code == 200
        assert "portrait.jpg" in body and "clip.mp4" in body
        assert "override-media-selected" in body

    def test_a_video_without_a_thumbnail_offers_no_image_url_for_its_tile(self):
        """The chosen tile draws ``<img :src="thumb_url">`` unless thumb_url is
        blank, so a video's .mp4 must not stand in for its thumbnail (it
        rendered as a broken image); a blank one makes the tile use <video>."""
        clip = self._asset("clip.mp4", media_type=MediaAsset.MediaType.VIDEO)
        response = self.client.get(
            reverse("composer:override_media_picker", kwargs={"workspace_id": self.workspace.id})
        )
        body = response.content.decode()
        assert f"id: '{clip.id}'" in body
        tile = body.split(f"id: '{clip.id}'", 1)[1].split("})", 1)[0]
        assert "thumb_url: ''" in tile
        assert _preview_media_item(clip)["thumb_url"] == ""
        assert _preview_media_item(self.square)["thumb_url"].endswith("square.jpg")

    def test_a_video_carries_its_length_for_the_tile_badge(self):
        clip = self._asset("clip.mp4", media_type=MediaAsset.MediaType.VIDEO, duration=15.2)
        response = self.client.get(
            reverse("composer:override_media_picker", kwargs={"workspace_id": self.workspace.id})
        )
        tile = response.content.decode().split(f"id: '{clip.id}'", 1)[1].split("})", 1)[0]
        assert "duration: 15.200000" in tile
        assert _preview_media_item(clip)["duration"] == 15.2

    def test_upload_rejects_non_media_files(self):
        response = self.client.post(
            reverse("composer:override_media_upload", kwargs={"workspace_id": self.workspace.id}),
            {"file": SimpleUploadedFile("notes.txt", b"just some text", content_type="image/jpeg")},
        )
        assert response.status_code == 400
        assert "image and video" in response.json()["error"]


class PublisherTests(PlatformMediaTestBase):
    """The publisher hands each platform its own media."""

    def _dispatch(self, platform_post):
        provider = MagicMock()
        provider.auth_type = AuthType.OAUTH2
        provider.supported_post_types = [PostType.TEXT, PostType.IMAGE, PostType.CAROUSEL]
        provider.needs_local_media = False
        provider.publish_is_async = False
        provider.publish_post.return_value = PublishResult(platform_post_id="p1", url=None, extra={})
        with (
            patch("apps.publisher.engine.get_provider", return_value=provider),
            patch("apps.publisher.engine._resolve_publish_credentials", return_value={}),
        ):
            PublishEngine()._dispatch_to_provider(platform_post)
        _token, content = provider.publish_post.call_args.args
        return content

    def test_each_platform_publishes_its_own_media(self):
        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save()
        ig_content = self._dispatch(PlatformPost.objects.select_related("social_account", "post").get(pk=self.ig_pp.pk))
        fb_content = self._dispatch(PlatformPost.objects.select_related("social_account", "post").get(pk=self.fb_pp.pk))
        assert [u.rsplit("/", 1)[-1] for u in ig_content.media_urls] == ["portrait.jpg"]
        assert [u.rsplit("/", 1)[-1] for u in fb_content.media_urls] == ["square.jpg"]

    def test_override_of_several_images_publishes_a_carousel(self):
        second = self._asset("second.jpg", width=1080, height=1350)
        self.ig_pp.platform_specific_media = [str(self.portrait.id), str(second.id)]
        self.ig_pp.save()
        content = self._dispatch(PlatformPost.objects.select_related("social_account", "post").get(pk=self.ig_pp.pk))
        assert [u.rsplit("/", 1)[-1] for u in content.media_urls] == ["portrait.jpg", "second.jpg"]
        assert content.post_type == PostType.CAROUSEL


class VersionSnapshotTests(PlatformMediaTestBase):
    def test_snapshot_records_media_override(self):
        from apps.composer.views import _save_version

        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save()
        _save_version(self.post, self.user)
        snapshot = self.post.versions.latest("version_number").snapshot
        by_account = {row["social_account_id"]: row for row in snapshot["platform_posts"]}
        assert by_account[str(self.instagram.id)]["media_override"] == [str(self.portrait.id)]
        assert by_account[str(self.facebook.id)]["media_override"] == []
        json.dumps(snapshot)  # stays JSON-serialisable


class DeletedOverrideAssetTests(PlatformMediaTestBase):
    """An override whose assets are all gone means the platform uses the post's media.

    That is what the composer shows on reopen (the panel reads "Uses the post's
    media"), so every gate and the publisher must agree with it rather than
    publish the row with no media at all.
    """

    def setUp(self):
        super().setUp()
        gone = self._asset("gone.jpg")
        self.gone_id = str(gone.id)
        gone.delete()

    def test_effective_media_falls_back_to_post_media(self):
        self.fb_pp.platform_specific_media = [self.gone_id]
        self.fb_pp.save()
        assert self.fb_pp.effective_media_assets() == [self.square]
        assert platform_post_media_types(self.fb_pp) == {"image"}

    def test_partly_gone_override_keeps_what_is_left(self):
        self.fb_pp.platform_specific_media = [self.gone_id, str(self.portrait.id)]
        self.fb_pp.save()
        assert self.fb_pp.effective_media_assets() == [self.portrait]

    def test_removing_post_media_still_strands_a_row_whose_override_is_gone(self):
        tiktok_pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.tiktok,
            status=PlatformPost.Status.SCHEDULED,
            platform_specific_media=[self.gone_id],
        )
        assert tiktok_pp.effective_media_assets() == [self.square]
        assert "TikTok" in media_change_blocker(self.post, media_types_after=set())


class OverrideAssetDeletionTests(PlatformMediaTestBase):
    """The library refuses to delete an asset a scheduled row publishes as its own media."""

    def test_asset_in_scheduled_override_is_protected(self):
        from apps.media_library.services import ProtectedAssetError, delete_asset

        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.status = PlatformPost.Status.SCHEDULED
        self.ig_pp.save()
        with self.assertRaises(ProtectedAssetError) as ctx:
            delete_asset(self.portrait)
        assert [ref["id"] for ref in ctx.exception.referencing_posts] == [str(self.post.id)]
        assert MediaAsset.objects.filter(pk=self.portrait.pk).exists()

    def test_legacy_asset_without_organization_is_protected(self):
        """Workspace assets from before the organization field may have none; the
        picker and publisher still accept them, so deletion must still see them."""
        from apps.media_library.services import ProtectedAssetError, delete_asset

        MediaAsset.objects.filter(pk=self.portrait.pk).update(organization=None)
        self.portrait.refresh_from_db()
        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.status = PlatformPost.Status.SCHEDULED
        self.ig_pp.save()
        assert self.ig_pp.effective_media_assets() == [self.portrait]
        with self.assertRaises(ProtectedAssetError):
            delete_asset(self.portrait)

    def test_shared_asset_in_scheduled_override_is_protected(self):
        from apps.media_library.services import ProtectedAssetError, delete_asset

        shared = self._asset("shared.jpg", shared=True)
        self.ig_pp.platform_specific_media = [str(shared.id)]
        self.ig_pp.status = PlatformPost.Status.SCHEDULED
        self.ig_pp.save()
        with self.assertRaises(ProtectedAssetError):
            delete_asset(shared)

    def test_asset_in_draft_override_can_be_deleted(self):
        from apps.media_library.services import delete_asset

        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save()
        delete_asset(self.portrait)
        assert not MediaAsset.objects.filter(pk=self.portrait.pk).exists()


class ApprovedOverrideEditTests(PlatformMediaTestBase):
    """Changing one platform's media on an approved post sends it back for review,
    exactly like changing the post's own media does."""

    def setUp(self):
        super().setUp()
        PlatformPost.objects.filter(post=self.post).update(status=PlatformPost.Status.APPROVED)
        self.ig_pp.refresh_from_db()
        self.save_url = reverse(
            "composer:save_post_edit",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id},
        )

    def _save(self, ig_media):
        return self.client.post(
            self.save_url,
            {
                "action": "save_draft",
                "title": "",
                "caption": "hello",
                "tags": "",
                "selected_accounts": f"{self.facebook.id},{self.instagram.id}",
                f"override_media_panel_{self.facebook.id}": "1",
                f"override_media_panel_{self.instagram.id}": "1",
                f"override_media_{self.instagram.id}": ig_media,
            },
        )

    def test_changing_override_media_reverts_approved(self):
        response = self._save(str(self.portrait.id))
        assert response.status_code in (200, 302), response.content[:300]
        self.ig_pp.refresh_from_db()
        assert self.ig_pp.platform_specific_media == [str(self.portrait.id)]
        assert self.ig_pp.status == PlatformPost.Status.PENDING_REVIEW

    def test_unchanged_override_keeps_approved(self):
        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save()
        self._save(str(self.portrait.id))
        self.ig_pp.refresh_from_db()
        assert self.ig_pp.status == PlatformPost.Status.APPROVED


class InstagramOwnMediaTests(PlatformMediaTestBase):
    """The Instagram card's Story choice and Reel cover follow the account's own
    media, as the publisher does: a post of images whose Instagram has its own
    lone video is a Reel there, and the reverse is not."""

    def setUp(self):
        super().setUp()
        self.clip = self._asset("clip.mp4", media_type=MediaAsset.MediaType.VIDEO)
        self.save_url = reverse(
            "composer:save_post_edit",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id},
        )

    def _save(self, own_media, **instagram_fields):
        ig = str(self.instagram.id)
        payload = {
            "action": "save_draft",
            "title": "",
            "caption": "hello",
            "tags": "",
            "selected_accounts": ig,
            f"override_media_panel_{ig}": "1",
            f"override_media_{ig}": own_media,
            f"instagram_panel_{ig}": "1",
        }
        payload.update({f"instagram_{key}_{ig}": value for key, value in instagram_fields.items()})
        response = self.client.post(self.save_url, payload)
        assert response.status_code in (200, 204, 302), response.content[:300]
        self.ig_pp.refresh_from_db()
        return self.ig_pp.platform_extra

    def test_own_lone_video_keeps_the_story_choice_and_the_cover(self):
        extra = self._save(str(self.clip.id), post_type="story", video_cover_timestamp_ms="1500")
        assert extra == {"post_type": "story", "video_cover_timestamp_ms": 1500}

    def test_own_carousel_drops_a_story_choice_and_a_cover_the_post_media_allowed(self):
        PostMedia.objects.filter(post=self.post).delete()
        PostMedia.objects.create(post=self.post, media_asset=self.clip, position=0)
        extra = self._save(f"{self.square.id},{self.portrait.id}", post_type="story", video_cover_timestamp_ms="1500")
        assert extra == {}

    def test_story_preview_is_judged_on_the_accounts_own_media(self):
        PostMedia.objects.create(post=self.post, media_asset=self.portrait, position=1)
        ig = str(self.instagram.id)
        response = self.client.post(
            reverse("composer:preview", kwargs={"workspace_id": self.workspace.id}),
            {
                "caption": "hello",
                "selected_accounts": ig,
                "_autosave_post_id": str(self.post.id),
                f"override_media_panel_{ig}": "1",
                f"override_media_{ig}": str(self.clip.id),
                f"instagram_post_type_{ig}": "story",
            },
        )
        assert response.status_code == 200
        (preview,) = response.context["previews"]
        assert preview["is_story"] and preview["has_media_override"]
        assert "Instagram Story" in response.content.decode()


class ApprovedOverrideQueueTests(PlatformMediaTestBase):
    """Add to Queue / Prioritise hit the same re-review check as Schedule and Publish Now:
    a changed override must not take an approved child into a queue slot."""

    def setUp(self):
        super().setUp()
        from datetime import time

        from apps.calendar.models import PostingSlot, Queue

        for account in (self.facebook, self.instagram):
            for day in range(7):
                PostingSlot.objects.create(social_account=account, day_of_week=day, time=time(9, 0))
            Queue.objects.create(workspace=self.workspace, name=account.account_name, social_account=account)
        PlatformPost.objects.filter(post=self.post).update(status=PlatformPost.Status.APPROVED)
        self.save_url = reverse(
            "composer:save_post_edit",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id},
        )

    def _queue(self, action, ig_media):
        return self.client.post(
            self.save_url,
            {
                "action": action,
                "title": "",
                "caption": "hello",
                "tags": "",
                "selected_accounts": f"{self.facebook.id},{self.instagram.id}",
                f"override_media_panel_{self.facebook.id}": "1",
                f"override_media_panel_{self.instagram.id}": "1",
                f"override_media_{self.instagram.id}": ig_media,
            },
        )

    def test_changed_override_is_not_queued_without_review(self):
        from apps.calendar.models import QueueEntry

        for action in ("add_to_queue", "add_to_queue_priority"):
            with self.subTest(action=action):
                PlatformPost.objects.filter(post=self.post).update(
                    status=PlatformPost.Status.APPROVED, platform_specific_media=None
                )
                response = self._queue(action, str(self.portrait.id))
                assert response.status_code in (200, 204, 302), response.content[:300]
                self.ig_pp.refresh_from_db()
                assert self.ig_pp.platform_specific_media == [str(self.portrait.id)]
                assert self.ig_pp.status == PlatformPost.Status.PENDING_REVIEW
                assert self.ig_pp.scheduled_at is None
                assert not QueueEntry.objects.filter(post=self.post).exists()

    def test_unchanged_override_still_queues(self):
        from apps.calendar.models import QueueEntry

        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save(update_fields=["platform_specific_media"])
        response = self._queue("add_to_queue", str(self.portrait.id))
        assert response.status_code in (200, 204, 302), response.content[:300]
        statuses = set(PlatformPost.objects.filter(post=self.post).values_list("status", flat=True))
        assert statuses == {PlatformPost.Status.SCHEDULED}
        assert QueueEntry.objects.filter(post=self.post).count() == 2


class ScheduledOverrideEditTests(PlatformMediaTestBase):
    """Save Draft skips the scheduling media check, so a changed override on an
    already-scheduled channel is checked on its own."""

    def setUp(self):
        super().setUp()
        self.video = self._asset("clip.mp4", media_type=MediaAsset.MediaType.VIDEO, width=1080, height=1920)
        self.tt_pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.tiktok,
            status=PlatformPost.Status.SCHEDULED,
            scheduled_at=timezone.now() + timedelta(days=1),
            platform_specific_media=[str(self.video.id)],
        )
        self.save_url = reverse(
            "composer:save_post_edit",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id},
        )

    def _save_draft(self, tiktok_media):
        return self.client.post(
            self.save_url,
            {
                "action": "save_draft",
                "title": "",
                "caption": "hello",
                "tags": "",
                "selected_accounts": f"{self.facebook.id},{self.tiktok.id}",
                f"override_media_panel_{self.tiktok.id}": "1",
                f"override_media_{self.tiktok.id}": tiktok_media,
            },
        )

    def test_removing_a_scheduled_channels_only_video_is_refused(self):
        response = self._save_draft("")
        assert response.status_code == 400
        assert "TikTok" in response.json()["errors"]["media"]
        self.tt_pp.refresh_from_db()
        assert self.tt_pp.platform_specific_media == [str(self.video.id)]
        assert self.tt_pp.status == PlatformPost.Status.SCHEDULED

    def test_swapping_for_another_video_saves(self):
        other = self._asset("other.mp4", media_type=MediaAsset.MediaType.VIDEO, width=1080, height=1920)
        response = self._save_draft(str(other.id))
        assert response.status_code in (200, 302), response.content[:300]
        self.tt_pp.refresh_from_db()
        assert self.tt_pp.platform_specific_media == [str(other.id)]


class ApprovalSurfaceMediaTests(PlatformMediaTestBase):
    """Reviewers (team and client) see the media each channel will publish."""

    def setUp(self):
        super().setUp()
        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save()

    def test_groups_channels_by_the_media_they_publish(self):
        from apps.composer.services import annotate_channel_media

        post = Post.objects.prefetch_related("platform_posts__social_account", "media_attachments__media_asset").get(
            pk=self.post.pk
        )
        annotate_channel_media([post], self.workspace)
        groups = {g["channels"]: (g["own"], g["assets"]) for g in post.channel_media}
        assert groups == {"Facebook": (False, [self.square]), "Instagram": (True, [self.portrait])}
        assert post.lead_media_asset == self.square

    def test_post_without_overrides_keeps_the_plain_view(self):
        from apps.composer.services import annotate_channel_media

        self.ig_pp.platform_specific_media = None
        self.ig_pp.save()
        post = Post.objects.prefetch_related("platform_posts__social_account", "media_attachments__media_asset").get(
            pk=self.post.pk
        )
        annotate_channel_media([post], self.workspace)
        assert post.channel_media is None

    def test_override_only_post_leads_with_the_channels_media(self):
        from apps.composer.services import annotate_channel_media

        PostMedia.objects.filter(post=self.post).delete()
        post = Post.objects.prefetch_related("platform_posts__social_account", "media_attachments__media_asset").get(
            pk=self.post.pk
        )
        annotate_channel_media([post], self.workspace)
        assert post.lead_media_asset == self.portrait
        groups = {g["channels"]: g["assets"] for g in post.channel_media}
        assert groups == {"Facebook": [], "Instagram": [self.portrait]}

    def test_team_approval_row_shows_each_channels_media(self):
        PlatformPost.objects.filter(post=self.post).update(status=PlatformPost.Status.PENDING_REVIEW)
        response = self.client.get(
            reverse("calendar:publish_tab_approvals", kwargs={"workspace_id": self.workspace.id})
        )
        assert response.status_code == 200
        body = response.content.decode()
        assert self.portrait.file.url in body
        assert "Instagram · own media" in body

    def test_client_approval_card_shows_each_channels_media(self):
        client_user = User.objects.create_user(
            email="client@example.com", password="testpass123", tos_accepted_at=timezone.now()
        )
        WorkspaceMembership.objects.create(
            user=client_user, workspace=self.workspace, workspace_role=WorkspaceMembership.WorkspaceRole.CLIENT
        )
        PlatformPost.objects.filter(post=self.post).update(status=PlatformPost.Status.PENDING_CLIENT)
        self.client.force_login(client_user)
        session = self.client.session
        session["is_portal_session"] = True
        session["portal_workspace_id"] = str(self.workspace.id)
        session.save()
        response = self.client.get(reverse("client_portal:approval_queue"))
        assert response.status_code == 200
        body = response.content.decode()
        assert self.portrait.file.url in body
        assert "Instagram · own media" in body


class AutosaveOverrideTests(PlatformMediaTestBase):
    """Autosave keeps a draft's per-platform media, so reopening it after "Saved"
    shows what was picked."""

    def setUp(self):
        super().setUp()
        self.url = reverse(
            "composer:autosave_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id}
        )

    def _autosave(self, **extra):
        return self.client.post(
            self.url,
            {
                "title": "",
                "caption": "hello",
                "tags": "",
                "selected_accounts": f"{self.facebook.id},{self.instagram.id}",
                **extra,
            },
        )

    def test_draft_override_is_autosaved_and_cleared(self):
        panel = {f"override_media_panel_{self.instagram.id}": "1"}
        response = self._autosave(**panel, **{f"override_media_{self.instagram.id}": str(self.portrait.id)})
        assert response.status_code == 200
        self.ig_pp.refresh_from_db()
        assert self.ig_pp.platform_specific_media == [str(self.portrait.id)]

        self._autosave(**panel)
        self.ig_pp.refresh_from_db()
        assert self.ig_pp.platform_specific_media is None

    def test_autosave_without_the_panel_leaves_the_override_alone(self):
        self.ig_pp.platform_specific_media = [str(self.portrait.id)]
        self.ig_pp.save()
        self._autosave()
        self.ig_pp.refresh_from_db()
        assert self.ig_pp.platform_specific_media == [str(self.portrait.id)]

    def test_autosave_leaves_scheduled_and_approved_rows_to_the_full_save(self):
        self.ig_pp.status = PlatformPost.Status.SCHEDULED
        self.ig_pp.save()
        self.fb_pp.status = PlatformPost.Status.APPROVED
        self.fb_pp.save()
        self._autosave(
            **{
                f"override_media_panel_{self.instagram.id}": "1",
                f"override_media_{self.instagram.id}": str(self.portrait.id),
                f"override_media_panel_{self.facebook.id}": "1",
                f"override_media_{self.facebook.id}": str(self.portrait.id),
            }
        )
        self.ig_pp.refresh_from_db()
        self.fb_pp.refresh_from_db()
        assert self.ig_pp.platform_specific_media is None
        assert self.fb_pp.platform_specific_media is None
        assert self.fb_pp.status == PlatformPost.Status.APPROVED


class OverrideUploadGuardTests(PlatformMediaTestBase):
    def test_composer_form_holds_its_save_while_override_media_uploads(self):
        """The form only carries finished override uploads, so its own save request
        is cancelled (htmx:before-request) while one is still in flight."""
        response = self.client.get(
            reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id})
        )
        body = response.content.decode()
        assert '@htmx:before-request="guardOverrideUploads($event)"' in body
        guard = body[body.index("guardOverrideUploads(event) {") :][:600]
        assert "Object.values(this.overrideMediaUploading).some(Boolean)" in guard
        assert "event.preventDefault()" in guard


class VersionDiffOverrideTests(PlatformMediaTestBase):
    def _rows(self, ig_media=None, *, legacy=False):
        rows = []
        for account in (self.facebook, self.instagram):
            row = {"social_account_id": str(account.id), "platform": account.platform, "caption_override": None}
            if not legacy:
                row["media_override"] = (ig_media or []) if account == self.instagram else []
            rows.append(row)
        return {"caption": "hello", "media": [], "platform_posts": rows}

    def test_snapshot_from_before_overrides_is_not_a_platform_change(self):
        from apps.approvals.views import _build_diff

        diff = _build_diff(self._rows(legacy=True), self._rows())
        assert diff["platforms_changed"] is False
        assert diff["platform_media_changes"] == []

    def test_override_change_is_shown_as_that_platforms_media(self):
        from apps.approvals.views import _build_diff

        diff = _build_diff(self._rows(), self._rows([str(self.portrait.id)]))
        assert diff["platforms_changed"] is False
        assert diff["platform_media_changes"] == [{"platform": "Instagram", "old": [], "new": [str(self.portrait.id)]}]

    def test_diff_view_renders_the_platform_media_change(self):
        from apps.composer.models import PostVersion

        PostVersion.objects.create(
            post=self.post, version_number=1, snapshot=self._rows(legacy=True), created_by=self.user
        )
        PostVersion.objects.create(
            post=self.post, version_number=2, snapshot=self._rows([str(self.portrait.id)]), created_by=self.user
        )
        response = self.client.get(
            reverse("approvals:version_diff", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id})
        )
        assert response.status_code == 200
        body = response.content.decode()
        assert "Instagram Media Changes" in body
        assert "Target platforms have been modified" not in body


class OwnMediaComposerStateTests(PlatformMediaTestBase):
    """The composer's per-account helpers judge Story and cover frames on the
    media the account publishes, as the publisher does."""

    def test_picked_media_carries_its_type_for_the_story_toggle(self):
        self._asset("loop.gif", media_type=MediaAsset.MediaType.GIF)
        response = self.client.get(
            reverse("composer:override_media_picker", kwargs={"workspace_id": self.workspace.id})
        )
        assert "media_type: 'gif'" in response.content.decode()

    def test_frame_picker_uses_the_accounts_first_own_video(self):
        response = self.client.get(
            reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id})
        )
        body = response.content.decode()
        assert "return this.accOwnMedia(accId).find(m => m.is_video) || null;" in body
        picker = body[body.index("openFramePicker(accId, mode = 'upload') {") :][:700]
        assert "const ownVideo = hasOwn ? this.accOwnVideo(accId) : null;" in picker
        assert "const attached = hasOwn ? null : document.querySelector('#media-list video');" in picker
        story = body[body.index("accSingleMedia(accId) {") :][:300]
        assert "(own[0].media_type || 'image') === 'image'" in story
