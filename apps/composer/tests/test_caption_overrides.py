"""Per-platform caption overrides in the composer.

Same marker contract as the platform panels: only a submit that carries
``override_panel_<id>`` may change a stored per-platform title or caption.
The edit page must hand saved overrides back to the composer, the preview must
show them, and calendar/list rows must show the caption that will publish.
"""

from django.urls import reverse

from apps.composer.models import PlatformPost, Post
from apps.composer.tests.test_account_scope import AccountScopeTestsBase
from apps.social_accounts.models import SocialAccount

OK_STATUSES = (200, 204, 302)


class CaptionOverrideTests(AccountScopeTestsBase):
    def setUp(self):
        super().setUp()
        self.facebook = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="facebook",
            account_platform_id="fb-page-1",
            account_name="Page",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.fb_pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.facebook,
            status=PlatformPost.Status.DRAFT,
        )

    def _fb_payload(self, panel=True, **values):
        account_id = str(self.facebook.id)
        fields = {f"override_panel_{account_id}": "1"} if panel else {}
        for key, value in values.items():
            fields[f"override_{key}_{account_id}"] = value
        return self._payload(selected_accounts=account_id, account_scope=account_id, **fields)

    def _save(self, data):
        response = self.client.post(self.save_url, data=data)
        self.assertIn(response.status_code, OK_STATUSES)
        self.fb_pp.refresh_from_db()

    def test_override_caption_round_trips(self):
        self._save(self._fb_payload(caption="Alleen voor Facebook"))

        self.assertEqual(self.fb_pp.platform_specific_caption, "Alleen voor Facebook")
        self.assertEqual(self.fb_pp.effective_caption, "Alleen voor Facebook")

    def test_empty_override_with_panel_clears_it(self):
        self.fb_pp.platform_specific_caption = "Oud"
        self.fb_pp.save(update_fields=["platform_specific_caption"])

        self._save(self._fb_payload(caption=""))

        self.assertIsNone(self.fb_pp.platform_specific_caption)
        self.assertEqual(self.fb_pp.effective_caption, "hello")

    def test_save_without_panel_keeps_stored_override(self):
        self.fb_pp.platform_specific_caption = "Bewaard"
        self.fb_pp.platform_specific_first_comment = "Eerste reactie"
        self.fb_pp.save(update_fields=["platform_specific_caption", "platform_specific_first_comment"])

        self._save(self._fb_payload(panel=False))

        self.assertEqual(self.fb_pp.platform_specific_caption, "Bewaard")
        self.assertEqual(self.fb_pp.platform_specific_first_comment, "Eerste reactie")

    def test_composer_save_does_not_wipe_first_comment_override(self):
        self.fb_pp.platform_specific_first_comment = "Eerste reactie"
        self.fb_pp.save(update_fields=["platform_specific_first_comment"])

        self._save(self._fb_payload(caption="Nieuw"))

        self.assertEqual(self.fb_pp.platform_specific_first_comment, "Eerste reactie")

    def test_edit_page_exposes_saved_override(self):
        self.fb_pp.platform_specific_caption = "Alleen voor Facebook"
        self.fb_pp.save(update_fields=["platform_specific_caption"])
        url = reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id})

        response = self.client.get(url, {"account": str(self.facebook.id)})

        self.assertEqual(response.status_code, 200)
        overrides = response.context["platform_overrides"]
        self.assertEqual(overrides[str(self.facebook.id)], {"title": "", "caption": "Alleen voor Facebook"})
        self.assertContains(response, 'id="composer-platform-overrides"')

    def test_preview_shows_override_caption(self):
        url = reverse("composer:preview", kwargs={"workspace_id": self.workspace.id})
        response = self.client.post(
            url,
            {
                "caption": "Basistekst",
                "selected_accounts": str(self.facebook.id),
                f"override_caption_{self.facebook.id}": "Facebooktekst",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Facebooktekst")
        self.assertNotContains(response, "Basistekst")


class CaptionSnippetTests(AccountScopeTestsBase):
    def test_platform_post_snippet_uses_effective_caption(self):
        self.tt_pp.platform_specific_caption = "TikToktekst"
        self.tt_pp.save(update_fields=["platform_specific_caption"])

        self.assertEqual(self.tt_pp.caption_snippet, "TikToktekst")
        self.assertEqual(self.yt_pp.caption_snippet, "hello")

    def test_post_snippet_falls_back_to_override_when_caption_empty(self):
        post = Post.objects.create(workspace=self.workspace, author=self.user, caption="")
        PlatformPost.objects.create(post=post, social_account=self.tiktok, platform_specific_caption="x" * 120)

        self.assertEqual(post.caption_snippet, "x" * 100 + "…")
