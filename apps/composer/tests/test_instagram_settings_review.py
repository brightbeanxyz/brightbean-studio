"""Instagram settings count as reviewed content.

Turning an approved feed post into a Story, inviting a collaborator, flipping
the AI label or moving the Reel cover changes what Instagram publishes as much
as editing the caption, so it sends the approved post back for review the same
way (``_reviewable_content_changed``).
"""

from apps.composer.models import PlatformPost
from apps.composer.tests.test_account_scope import AccountScopeTestsBase
from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount

OK_STATUSES = (200, 204, 302)


class InstagramSettingsTestsBase(AccountScopeTestsBase):
    """An approved Instagram row on a post with one video attached."""

    def setUp(self):
        super().setUp()
        self.instagram = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="instagram",
            account_platform_id="ig-1",
            account_name="Instagram Account",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.instagram_pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.instagram,
            status=PlatformPost.Status.APPROVED,
        )
        self._attach(MediaAsset.MediaType.VIDEO, "reel.mp4", post=self.post)

    def _instagram_payload(self, **fields):
        account_id = str(self.instagram.id)
        prefixed = {f"instagram_{name}_{account_id}": value for name, value in fields.items()}
        return self._payload(
            selected_accounts=account_id,
            account_scope=account_id,
            title=self.post.title,
            caption=self.post.caption,
            **{f"instagram_panel_{account_id}": "1"},
            **prefixed,
        )

    def _save(self, data):
        response = self.client.post(self.save_url, data=data)
        self.assertIn(response.status_code, OK_STATUSES)
        self.instagram_pp.refresh_from_db()


class InstagramSettingsReReviewTests(InstagramSettingsTestsBase):
    def test_an_unchanged_save_keeps_the_approval(self):
        self._save(self._instagram_payload(post_type="feed"))

        self.assertEqual(self.instagram_pp.status, PlatformPost.Status.APPROVED)

    def test_switching_to_a_story_sends_it_back_for_review(self):
        self._save(self._instagram_payload(post_type="story"))

        self.assertEqual(self.instagram_pp.platform_extra["post_type"], "story")
        self.assertEqual(self.instagram_pp.status, PlatformPost.Status.PENDING_REVIEW)

    def test_inviting_a_collaborator_sends_it_back_for_review(self):
        self._save(self._instagram_payload(collaborators="alice"))

        self.assertEqual(self.instagram_pp.status, PlatformPost.Status.PENDING_REVIEW)

    def test_the_ai_label_sends_it_back_for_review(self):
        self._save(self._instagram_payload(is_ai_generated="true"))

        self.assertEqual(self.instagram_pp.status, PlatformPost.Status.PENDING_REVIEW)

    def test_a_new_reel_cover_sends_it_back_for_review(self):
        self._save(self._instagram_payload(video_cover_timestamp_ms="1500"))

        self.assertEqual(self.instagram_pp.status, PlatformPost.Status.PENDING_REVIEW)

    def test_a_story_edit_cannot_be_scheduled_on_the_old_approval(self):
        from datetime import timedelta

        from django.utils import timezone

        when = timezone.now() + timedelta(days=1)
        self._save(
            self._instagram_payload(post_type="story")
            | {
                "action": "schedule",
                "scheduled_date": when.strftime("%Y-%m-%d"),
                "scheduled_time": when.strftime("%H:%M"),
            }
        )

        self.assertEqual(self.instagram_pp.status, PlatformPost.Status.PENDING_REVIEW)


class InstagramSettingsAutosaveTests(InstagramSettingsTestsBase):
    """The 30-second autosave stores the Instagram settings a save would."""

    def setUp(self):
        super().setUp()
        self.instagram_pp.status = PlatformPost.Status.DRAFT
        self.instagram_pp.save(update_fields=["status"])

    def _autosave(self, data):
        response = self.client.post(self.autosave_url, data=data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Saved", response.content.decode())
        self.instagram_pp.refresh_from_db()

    def test_autosave_stores_the_instagram_settings(self):
        self._autosave(
            self._instagram_payload(
                post_type="story",
                collaborators="alice, bob",
                is_ai_generated="true",
                video_cover_timestamp_ms="1500",
            )
        )

        self.assertEqual(
            self.instagram_pp.platform_extra,
            {
                "post_type": "story",
                "collaborators": ["alice", "bob"],
                "is_ai_generated": True,
                "video_cover_timestamp_ms": 1500,
            },
        )

    def test_autosave_without_the_panel_leaves_the_settings_alone(self):
        self.instagram_pp.platform_extra = {"post_type": "story"}
        self.instagram_pp.save(update_fields=["platform_extra"])
        account_id = str(self.instagram.id)

        self._autosave(self._payload(selected_accounts=account_id, account_scope=account_id))

        self.assertEqual(self.instagram_pp.platform_extra, {"post_type": "story"})

    def test_autosave_keeps_a_stored_list_over_an_invalid_one(self):
        self.instagram_pp.platform_extra = {"collaborators": ["alice"]}
        self.instagram_pp.save(update_fields=["platform_extra"])

        self._autosave(self._instagram_payload(collaborators="alice, not a..name"))

        self.assertEqual(self.instagram_pp.platform_extra, {"collaborators": ["alice"]})

    def test_autosave_does_not_touch_a_published_row(self):
        self.instagram_pp.status = PlatformPost.Status.PUBLISHED
        self.instagram_pp.save(update_fields=["status"])
        account_id = str(self.instagram.id)

        # Scoped to the failed TikTok sibling, so the post is still writable.
        response = self.client.post(
            self.autosave_url,
            data=self._payload(
                selected_accounts=f"{account_id},{self.tiktok.id}",
                account_scope=str(self.tiktok.id),
                **{f"instagram_panel_{account_id}": "1", f"instagram_post_type_{account_id}": "story"},
            ),
        )

        self.assertIn("Saved", response.content.decode())
        self.instagram_pp.refresh_from_db()
        self.assertNotIn("post_type", self.instagram_pp.platform_extra or {})

    def test_an_autosaved_story_sends_an_approved_post_back_for_review(self):
        self.instagram_pp.status = PlatformPost.Status.APPROVED
        self.instagram_pp.save(update_fields=["status"])

        self._autosave(self._instagram_payload(post_type="story"))

        self.assertEqual(self.instagram_pp.platform_extra["post_type"], "story")
        self.assertEqual(self.instagram_pp.status, PlatformPost.Status.PENDING_REVIEW)
