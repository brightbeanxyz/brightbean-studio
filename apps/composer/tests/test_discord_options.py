"""Discord's per-post options: saved by the composer, sent by the publisher."""

from datetime import timedelta
from unittest.mock import patch

import httpx
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.publisher.engine import PublishEngine
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.discord import API_BASE

GUILD = "290926792226357250"
CHANNEL = "345626669224982402"
WEBHOOK = "347114750880120863"
SECRET = "webhook-token-from-discord-for-tests-only"
MESSAGE_ID = "999000111222333444"
MESSAGE_URL = f"https://discord.com/channels/{GUILD}/{CHANNEL}/{MESSAGE_ID}"


def _channel(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="discord",
        account_platform_id=CHANNEL,
        account_name="#announcements",
        account_handle="Acme Community",
        oauth_access_token=f"{GUILD}:{CHANNEL}:{WEBHOOK}:{SECRET}",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


class DiscordComposerOptionsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com", password="testpass123", tos_accepted_at=timezone.now()
        )
        self.org = Organization.objects.create(name="Test Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="Test Workspace")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        WorkspaceMembership.objects.create(
            user=self.user, workspace=self.workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
        )
        self.client.force_login(self.user)
        self.channel = _channel(self.workspace)
        self.post = Post.objects.create(workspace=self.workspace, author=self.user, caption="hello")
        self.pp = PlatformPost.objects.create(post=self.post, social_account=self.channel)
        self.save_url = reverse(
            "composer:save_post_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id}
        )

    def _save(self, **extra):
        payload = {
            "action": "save_draft",
            "title": "",
            "caption": "hello",
            "tags": "",
            "selected_accounts": str(self.channel.id),
            **extra,
        }
        response = self.client.post(self.save_url, payload)
        assert response.status_code in (200, 302), response.content[:300]
        self.pp.refresh_from_db()
        return self.pp.platform_extra

    def test_ticked_options_are_stored(self):
        acc = self.channel.id
        extra = self._save(
            **{
                f"discord_panel_{acc}": "1",
                f"discord_allow_mentions_{acc}": "true",
                f"discord_silent_{acc}": "true",
            }
        )
        assert extra == {
            "discord_allow_mentions": True,
            "discord_silent": True,
            "discord_suppress_embeds": False,
        }

    def test_unticking_clears_an_option(self):
        self.pp.platform_extra = {"discord_allow_mentions": True, "discord_message_url": MESSAGE_URL}
        self.pp.save()
        extra = self._save(**{f"discord_panel_{self.channel.id}": "1"})
        assert extra["discord_allow_mentions"] is False
        # What the publisher recorded on the row is not the composer's to drop.
        assert extra["discord_message_url"] == MESSAGE_URL

    def test_a_save_without_the_panel_leaves_the_options_alone(self):
        self.pp.platform_extra = {"discord_allow_mentions": True}
        self.pp.save()
        assert self._save() == {"discord_allow_mentions": True}

    def test_the_composer_offers_the_options_and_reloads_them(self):
        self.pp.platform_extra = {"discord_silent": True}
        self.pp.save()
        response = self.client.get(
            reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id})
        )
        html = response.content.decode()
        assert response.status_code == 200
        assert "Discord Settings" in html
        assert "discord_allow_mentions_" in html
        assert response.context["platform_extras"][str(self.channel.id)] == {"discord_silent": True}

    def _preview(self, caption, webhook, **extra):
        """The preview, with Discord answering ``webhook`` (or an exception)."""

        def discord(method, url, **kwargs):
            if isinstance(webhook, Exception):
                raise webhook
            return httpx.Response(200, json=webhook, request=httpx.Request(method, url))

        with patch.object(httpx.Client, "request", side_effect=discord) as request:
            response = self.client.post(
                reverse("composer:preview", kwargs={"workspace_id": self.workspace.id}),
                {"caption": caption, "selected_accounts": str(self.channel.id), **extra},
            )
        assert response.status_code == 200
        return response.content.decode(), request

    def test_the_preview_is_a_discord_message_from_the_webhook(self):
        html, _request = self._preview(
            "Winter sale starts **today**", {"id": WEBHOOK, "name": "Acme News", "avatar": "hash1"}
        )
        assert "Winter sale starts <strong>today</strong>" in html
        assert "#announcements" in html
        # Posted under the webhook's name and picture, not the server's.
        assert ">Acme News<" in html
        assert f"https://cdn.discordapp.com/avatars/{WEBHOOK}/hash1.png" in html
        assert ">APP<" in html

    def test_the_preview_asks_discord_once_not_on_every_keystroke(self):
        hook = {"id": WEBHOOK, "name": "Acme News", "avatar": None}
        _html, first = self._preview("a", hook)
        _html, second = self._preview("ab", hook)
        assert first.call_count == 1
        assert second.call_count == 0

    def test_the_preview_survives_discord_not_answering(self):
        html, _request = self._preview("hello", httpx.ConnectError("no route"))
        assert "hello" in html
        assert ">Acme Community<" in html

    def test_everyone_is_only_highlighted_when_it_will_ping(self):
        hook = {"id": WEBHOOK, "name": "Acme News", "avatar": None}
        plain, _request = self._preview("@everyone sale", hook)
        assert "@everyone sale" in plain
        pinged, _request = self._preview(
            "@everyone sale", hook, **{f"discord_allow_mentions_{self.channel.id}": "true"}
        )
        assert "@everyone</span> sale" in pinged


class DiscordPublishTests(TransactionTestCase):
    """A scheduled post goes through the real engine and the real provider."""

    def setUp(self):
        self.org = Organization.objects.create(name="Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="WS")
        self.channel = _channel(self.workspace)
        past = timezone.now() - timedelta(minutes=5)
        self.post = Post.objects.create(workspace=self.workspace, caption="@everyone Winter sale", scheduled_at=past)
        self.pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.channel,
            status=PlatformPost.Status.SCHEDULED,
            scheduled_at=past,
            platform_extra={"discord_allow_mentions": True, "discord_silent": False, "discord_suppress_embeds": True},
        )

    def _publish(self, status, body):
        sent = []

        def discord(method, url, **kwargs):
            sent.append({"method": method, "url": url, **kwargs})
            return httpx.Response(status, json=body, request=httpx.Request(method, url))

        with patch.object(httpx.Client, "request", side_effect=discord):
            PublishEngine()._publish_post_group(self.post, [self.pp])
        self.pp.refresh_from_db()
        return sent

    def test_the_message_is_sent_with_its_options_and_recorded(self):
        (sent,) = self._publish(200, {"id": MESSAGE_ID, "channel_id": CHANNEL})

        assert sent["method"] == "POST"
        assert sent["url"] == f"{API_BASE}/webhooks/{WEBHOOK}/{SECRET}"
        assert sent["json"] == {
            "content": "@everyone Winter sale",
            "allowed_mentions": {"parse": ["users", "roles", "everyone"]},
            "flags": 1 << 2,
        }
        assert self.pp.status == PlatformPost.Status.PUBLISHED
        assert self.pp.platform_post_id == MESSAGE_ID
        assert self.pp.platform_extra["discord_message_url"] == MESSAGE_URL
        # The options are still there for anyone reopening the post.
        assert self.pp.platform_extra["discord_allow_mentions"] is True

    def test_a_deleted_webhook_fails_once_with_what_to_do(self):
        sent = self._publish(404, {"message": "Unknown Webhook", "code": 10015})

        assert len(sent) == 1
        assert self.pp.status == PlatformPost.Status.FAILED
        assert "Reconnect" in self.pp.publish_error or "reconnect" in self.pp.publish_error
