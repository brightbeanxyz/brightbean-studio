"""Tests for the post review page (every post, one at a time, with notes)."""

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.approvals.models import PostComment
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class ReviewTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Review Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="Review WS")
        self.owner = self._member("owner@example.com", "owner")
        self.account = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="linkedin_personal",
            account_platform_id="li-review-1",
            account_name="LI",
            connection_status="connected",
        )
        now = timezone.now()
        self.old = self._post("Already out", "published", published_at=now - timedelta(days=3))
        self.next = self._post("Next one", "scheduled", scheduled_at=now + timedelta(days=1))
        self.later = self._post("Later one", "scheduled", scheduled_at=now + timedelta(days=5))
        self.url = reverse("calendar:review", kwargs={"workspace_id": self.workspace.id})
        self.client.force_login(self.owner)

    def _member(self, email, role):
        user = User.objects.create_user(email=email, password="testpass123", tos_accepted_at=timezone.now())
        # Drop the organization and workspace that signup provisions, so the
        # RBAC middleware can only pick the test ones.
        auto_org_ids = list(OrgMembership.objects.filter(user=user).values_list("organization_id", flat=True))
        WorkspaceMembership.objects.filter(user=user).delete()
        OrgMembership.objects.filter(user=user).delete()
        Organization.objects.filter(id__in=auto_org_ids).delete()
        OrgMembership.objects.create(user=user, organization=self.org, org_role="member")
        WorkspaceMembership.objects.create(user=user, workspace=self.workspace, workspace_role=role)
        return user

    def _post(self, caption, status, **dates):
        post = Post.objects.create(workspace=self.workspace, author=self.owner, caption=caption)
        PlatformPost.objects.create(post=post, social_account=self.account, status=status, **dates)
        return post

    def test_opens_on_the_next_post_due(self):
        response = self.client.get(self.url)

        self.assertContains(response, "Next one")
        self.assertContains(response, "Post 2 of 3")
        self.assertContains(response, "not published")
        self.assertContains(response, f"?post={self.old.id}")
        self.assertContains(response, f"?post={self.later.id}")

    def test_previous_reaches_a_published_post(self):
        response = self.client.get(self.url, {"post": str(self.old.id)})

        self.assertContains(response, "Already out")
        self.assertContains(response, "Published ✓")
        self.assertNotContains(response, 'id="review-previous"')

    def test_copies_of_one_post_on_the_same_day_are_one_item(self):
        twin = Post.objects.create(workspace=self.workspace, author=self.owner, caption="Next one")
        from apps.composer.models import PostMedia
        from apps.media_library.models import MediaAsset

        asset = MediaAsset.objects.create(
            organization=self.org, workspace=self.workspace, filename="a.jpg", media_type="image"
        )
        PostMedia.objects.create(post=self.next, media_asset=asset, position=0)
        PostMedia.objects.create(post=twin, media_asset=asset, position=0)
        PlatformPost.objects.create(
            post=twin,
            social_account=self.account,
            status="scheduled",
            scheduled_at=PlatformPost.objects.get(post=self.next).scheduled_at,
        )

        response = self.client.get(self.url)

        self.assertContains(response, "of 3")

    def test_a_long_note_is_saved_as_an_internal_comment(self):
        note = "Please change the price.\n" * 2000

        response = self.client.post(self.url, {"post": str(self.later.id), "body": note})

        comment = PostComment.objects.get(post=self.later)
        self.assertEqual(comment.body, note.strip())
        self.assertEqual(comment.visibility, PostComment.Visibility.INTERNAL)
        self.assertEqual(comment.author, self.owner)
        self.assertRedirects(response, f"{self.url}?post={self.later.id}&saved=1")
        self.assertContains(self.client.get(self.url, {"post": str(self.later.id)}), "Please change the price.")

    def test_an_empty_note_saves_nothing(self):
        self.client.post(self.url, {"post": str(self.next.id), "body": "   "})

        self.assertFalse(PostComment.objects.exists())

    def test_clients_and_outsiders_are_refused(self):
        self.client.force_login(self._member("client@example.com", "client"))
        self.assertEqual(self.client.get(self.url).status_code, 403)

        outsider = User.objects.create_user(
            email="x@example.com", password="testpass123", tos_accepted_at=timezone.now()
        )
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_an_empty_workspace_says_so(self):
        Post.objects.all().delete()

        self.assertContains(self.client.get(self.url), "no posts to review")
