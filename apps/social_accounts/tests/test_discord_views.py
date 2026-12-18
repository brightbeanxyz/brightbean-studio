"""Tests for connecting a Discord channel and its settings page.

The real provider runs throughout; only ``httpx.Client.request`` is replaced,
by a small stand-in for Discord that answers by method and URL.
"""

import copy
from unittest.mock import patch

import httpx
import pytest
from django.contrib.messages import get_messages
from django.urls import reverse

from apps.social_accounts.discord_views import TEST_MESSAGE, clean_channel_name
from apps.social_accounts.models import SocialAccount
from apps.social_accounts.views import OAUTH_SESSION_KEY, _sign_state
from providers.discord import API_BASE, CDN_BASE, DiscordProvider

GUILD = "290926792226357250"
CHANNEL = "345626669224982402"
OLD_WEBHOOK = "347114750880120863"
OLD_SECRET = "oldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldold"
NEW_WEBHOOK = "447114750880120999"
NEW_SECRET = "newnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnew"
OLD_TOKEN = f"{GUILD}:{CHANNEL}:{OLD_WEBHOOK}:{OLD_SECRET}"
NEW_TOKEN = f"{GUILD}:{CHANNEL}:{NEW_WEBHOOK}:{NEW_SECRET}"
OLD_URL = f"{API_BASE}/webhooks/{OLD_WEBHOOK}/{OLD_SECRET}"
NEW_URL = f"{API_BASE}/webhooks/{NEW_WEBHOOK}/{NEW_SECRET}"
PNG = b"\x89PNG\r\n\x1a\n-icon-bytes"


class Discord:
    """Answers the handful of calls a connection makes, and records them."""

    def __init__(self, **overrides):
        self.calls = []
        self.routes = {
            ("POST", f"{API_BASE}/oauth2/token"): (
                200,
                {
                    "access_token": "user-token",
                    "token_type": "Bearer",
                    "scope": "webhook.incoming guilds",
                    "webhook": {"id": NEW_WEBHOOK, "token": NEW_SECRET, "channel_id": CHANNEL, "guild_id": GUILD},
                },
            ),
            ("GET", f"{API_BASE}/users/@me/guilds"): (200, [{"id": GUILD, "name": "Acme Community", "icon": "abc123"}]),
            ("GET", f"{CDN_BASE}/icons/{GUILD}/abc123.png?size=128"): (200, PNG),
            ("GET", f"{CDN_BASE}/avatars/{OLD_WEBHOOK}/oldavatar.png?size=128"): (200, b"\x89PNG-old-avatar"),
            ("GET", OLD_URL): (200, {"id": OLD_WEBHOOK, "name": "Acme News", "avatar": "oldavatar"}),
            ("GET", NEW_URL): (200, {"id": NEW_WEBHOOK, "name": "Acme Community", "avatar": None}),
            ("PATCH", OLD_URL): (200, {"id": OLD_WEBHOOK}),
            ("PATCH", NEW_URL): (200, {"id": NEW_WEBHOOK}),
            ("DELETE", OLD_URL): (204, None),
            ("DELETE", NEW_URL): (204, None),
            ("POST", OLD_URL): (200, {"id": "999000111222333444", "channel_id": CHANNEL}),
            ("POST", NEW_URL): (200, {"id": "999000111222333444", "channel_id": CHANNEL}),
        }
        for key, value in overrides.items():
            method, _, name = key.partition("_")
            url = {"old": OLD_URL, "new": NEW_URL, "guilds": f"{API_BASE}/users/@me/guilds"}[name]
            self.routes[(method.upper(), url)] = value

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs, "json": copy.deepcopy(kwargs.get("json"))})
        status, body = self.routes[(method, url)]
        request = httpx.Request(method, url)
        if isinstance(body, bytes):
            return httpx.Response(status, content=body, request=request)
        if body is None:
            return httpx.Response(status, request=request)
        return httpx.Response(status, json=body, request=request)

    def sent(self, method, url=None):
        return [c for c in self.calls if c["method"] == method and (url is None or c["url"] == url)]


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Test WS", organization=organization)


@pytest.fixture
def authenticated_client(client, user, organization, workspace):
    from apps.members.models import OrgMembership, WorkspaceMembership

    OrgMembership.objects.create(user=user, organization=organization, org_role="owner")
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="manager")
    client.force_login(user)
    return client


@pytest.fixture
def provider():
    return DiscordProvider({"client_id": "cid", "client_secret": "csecret"})


def _account(workspace, **fields):
    defaults = {
        "platform": "discord",
        "account_platform_id": CHANNEL,
        "account_name": "#announcements",
        "account_handle": "Acme Community",
        "oauth_access_token": OLD_TOKEN,
        "connection_status": SocialAccount.ConnectionStatus.CONNECTED,
    }
    return SocialAccount.objects.create(workspace=workspace, **{**defaults, **fields})


def _callback(client, workspace, user, provider, discord):
    nonce = "nonce-discord"
    session = client.session
    session[OAUTH_SESSION_KEY] = {"nonce": nonce}
    session.save()
    state = _sign_state(workspace.id, "discord", user.id, nonce)
    url = reverse("social_accounts:oauth_callback", kwargs={"platform": "discord"})
    with (
        patch("apps.social_accounts.views._get_provider_for_platform", return_value=provider),
        patch.object(httpx.Client, "request", side_effect=discord),
    ):
        return client.get(url, {"code": "auth-code", "state": state})


def _settings_url(workspace, account, name="discord_channel"):
    return reverse(f"social_accounts:{name}", kwargs={"workspace_id": workspace.id, "account_id": account.id})


def _with_discord(discord, provider):
    return (
        patch("apps.social_accounts.discord_views._provider_for", return_value=provider),
        patch.object(httpx.Client, "request", side_effect=discord),
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("announcements", "#announcements"), (" #  news   and updates ", "#news and updates"), ("#", ""), ("", "")],
)
def test_clean_channel_name(raw, expected):
    assert clean_channel_name(raw) == expected


class TestConnect:
    def test_a_new_channel_is_stored_and_sent_to_be_named(self, authenticated_client, workspace, user, provider):
        discord = Discord()
        response = _callback(authenticated_client, workspace, user, provider, discord)

        account = SocialAccount.objects.get(workspace=workspace, platform="discord")
        assert response.status_code == 302
        assert response.url == _settings_url(workspace, account)
        assert account.account_platform_id == CHANNEL
        # Named after the server until someone says what the channel is called.
        assert account.account_name == "Acme Community"
        assert account.account_handle == ""
        assert account.avatar_url == f"{CDN_BASE}/icons/{GUILD}/abc123.png?size=128"
        assert account.oauth_access_token == NEW_TOKEN
        assert account.oauth_refresh_token == ""
        assert account.token_expires_at is None
        assert account.connection_status == SocialAccount.ConnectionStatus.CONNECTED

    def test_a_new_webhook_posts_as_the_server(self, authenticated_client, workspace, user, provider):
        discord = Discord()
        _callback(authenticated_client, workspace, user, provider, discord)

        (patched,) = discord.sent("PATCH", NEW_URL)
        assert patched["json"]["name"] == "Acme Community"
        assert patched["json"]["avatar"].startswith("data:image/png;base64,")
        assert discord.sent("DELETE") == []

    def test_a_failed_server_lookup_still_connects(self, authenticated_client, workspace, user, provider):
        discord = Discord(get_guilds=(500, {"message": "boom"}))
        response = _callback(authenticated_client, workspace, user, provider, discord)

        account = SocialAccount.objects.get(workspace=workspace, platform="discord")
        assert response.url == _settings_url(workspace, account)
        assert account.account_name == "Discord server"
        assert account.oauth_access_token == NEW_TOKEN
        # Nothing to name the webhook after, so it is left as Discord made it.
        assert discord.sent("PATCH") == []

    def test_a_webhook_that_cannot_be_dressed_still_connects(self, authenticated_client, workspace, user, provider):
        discord = Discord(patch_new=(500, {"message": "boom"}))
        _callback(authenticated_client, workspace, user, provider, discord)
        assert SocialAccount.objects.get(workspace=workspace, platform="discord").oauth_access_token == NEW_TOKEN

    def test_reconnecting_keeps_the_name_and_replaces_the_webhook(
        self, authenticated_client, workspace, user, provider
    ):
        existing = _account(workspace, connection_status=SocialAccount.ConnectionStatus.ERROR, last_error="gone")
        discord = Discord()
        response = _callback(authenticated_client, workspace, user, provider, discord)

        assert SocialAccount.objects.filter(workspace=workspace, platform="discord").count() == 1
        existing.refresh_from_db()
        assert response.url == reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
        assert existing.account_name == "#announcements"
        assert existing.account_handle == "Acme Community"
        assert existing.oauth_access_token == NEW_TOKEN
        assert existing.connection_status == SocialAccount.ConnectionStatus.CONNECTED
        assert existing.last_error == ""
        # The new webhook takes over the old one's name and picture, and the
        # old one is removed from the server's integration list.
        (patched,) = discord.sent("PATCH", NEW_URL)
        assert patched["json"]["name"] == "Acme News"
        assert patched["json"]["avatar"].startswith("data:image/png;base64,")
        assert len(discord.sent("DELETE", OLD_URL)) == 1
        assert discord.sent("DELETE", NEW_URL) == []
        shown = [str(m) for m in get_messages(response.wsgi_request)]
        assert "Reconnected #announcements." in shown

    def test_reconnecting_after_the_webhook_was_deleted(self, authenticated_client, workspace, user, provider):
        gone = (404, {"message": "Unknown Webhook", "code": 10015})
        existing = _account(workspace)
        discord = Discord(get_old=gone, delete_old=gone)
        _callback(authenticated_client, workspace, user, provider, discord)

        existing.refresh_from_db()
        assert existing.oauth_access_token == NEW_TOKEN
        assert existing.account_name == "#announcements"
        (patched,) = discord.sent("PATCH", NEW_URL)
        assert patched["json"]["name"] == "Acme Community"

    def test_reconnecting_a_channel_that_was_never_named_asks_again(
        self, authenticated_client, workspace, user, provider
    ):
        existing = _account(workspace, account_name="Old Server Name", account_handle="")
        response = _callback(authenticated_client, workspace, user, provider, Discord())

        existing.refresh_from_db()
        assert response.url == _settings_url(workspace, existing)
        assert existing.account_name == "Acme Community"
        assert existing.account_handle == ""

    def test_a_second_channel_is_a_second_account(self, authenticated_client, workspace, user, provider):
        _account(workspace, account_platform_id="111111111111111111", account_name="#general")
        discord = Discord()
        _callback(authenticated_client, workspace, user, provider, discord)

        assert SocialAccount.objects.filter(workspace=workspace, platform="discord").count() == 2
        assert discord.sent("DELETE") == []

    def test_connect_starts_at_discords_consent_screen(self, authenticated_client, workspace, organization):
        from apps.credentials.models import PlatformCredential

        PlatformCredential.objects.create(
            organization=organization,
            platform="discord",
            credentials={"client_id": "cid", "client_secret": "csecret"},
            is_configured=True,
        )
        url = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})

        page = authenticated_client.get(url)
        assert "Messages in a server channel" in page.content.decode()

        response = authenticated_client.post(url, {"platform": "discord"})
        assert response.status_code == 302
        assert response.url.startswith("https://discord.com/oauth2/authorize?")
        assert "scope=webhook.incoming+guilds" in response.url
        assert "callback%2Fdiscord%2F" in response.url


class TestChannelSettings:
    def test_the_first_visit_asks_for_the_channel_name(self, authenticated_client, workspace, provider):
        account = _account(workspace, account_name="Acme Community", account_handle="", oauth_access_token=NEW_TOKEN)
        with_provider, with_http = _with_discord(Discord(), provider)
        with with_provider, with_http:
            response = authenticated_client.get(_settings_url(workspace, account))

        html = response.content.decode()
        assert response.status_code == 200
        assert "Name this channel" in html
        assert "Save and finish" in html
        assert f"https://discord.com/channels/{GUILD}/{CHANNEL}" in html
        # The name Discord has for the webhook is offered as the "Post as" name.
        assert 'name="posting_name" value="Acme Community"' in html

    def test_naming_the_channel_finishes_the_connection(self, authenticated_client, workspace, provider):
        account = _account(workspace, account_name="Acme Community", account_handle="", oauth_access_token=NEW_TOKEN)
        discord = Discord()
        with_provider, with_http = _with_discord(discord, provider)
        with with_provider, with_http:
            response = authenticated_client.post(
                _settings_url(workspace, account),
                {"channel_name": " #Announcements ", "posting_name": "Acme Community"},
            )

        account.refresh_from_db()
        assert response.status_code == 302
        assert response.url == reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
        assert account.account_name == "#Announcements"
        assert account.account_handle == "Acme Community"
        # The posting name did not change, so Discord is not asked to change it.
        assert discord.sent("PATCH") == []
        shown = [str(m) for m in get_messages(response.wsgi_request)]
        assert "Connected #Announcements on Acme Community." in shown

    def test_a_new_posting_name_is_sent_to_discord(self, authenticated_client, workspace, provider):
        account = _account(workspace)
        discord = Discord()
        with_provider, with_http = _with_discord(discord, provider)
        with with_provider, with_http:
            response = authenticated_client.post(
                _settings_url(workspace, account),
                {"channel_name": "news", "posting_name": "Acme   Updates"},
            )

        account.refresh_from_db()
        assert response.url == reverse("social_accounts:list", kwargs={"workspace_id": workspace.id})
        assert account.account_name == "#news"
        assert account.account_handle == "Acme Community"
        (patched,) = discord.sent("PATCH", OLD_URL)
        assert patched["json"] == {"name": "Acme Updates"}

    @pytest.mark.parametrize(
        ("form", "field", "fragment"),
        [
            ({"channel_name": " # ", "posting_name": ""}, "channel_name", "Type the channel"),
            ({"channel_name": "news", "posting_name": "Discord Bot"}, "posting_name", "does not allow that name"),
        ],
    )
    def test_bad_input_is_explained_and_nothing_is_saved(
        self, authenticated_client, workspace, provider, form, field, fragment
    ):
        account = _account(workspace, account_name="Acme Community", account_handle="")
        discord = Discord()
        with_provider, with_http = _with_discord(discord, provider)
        with with_provider, with_http:
            response = authenticated_client.post(_settings_url(workspace, account), form)

        account.refresh_from_db()
        assert response.status_code == 400
        assert fragment in response.content.decode()
        assert account.account_handle == ""
        assert discord.sent("PATCH") == []

    def test_a_rename_discord_refuses_keeps_what_was_typed(self, authenticated_client, workspace, provider):
        account = _account(workspace)
        discord = Discord(patch_old=(400, {"message": "Invalid Form Body", "code": 50035}))
        with_provider, with_http = _with_discord(discord, provider)
        with with_provider, with_http:
            response = authenticated_client.post(
                _settings_url(workspace, account), {"channel_name": "news", "posting_name": "Acme Updates"}
            )

        html = response.content.decode()
        account.refresh_from_db()
        assert response.status_code == 400
        assert "Discord did not accept the change" in html
        assert 'value="Acme Updates"' in html
        assert account.account_name == "#announcements"

    def test_a_deleted_webhook_is_called_out(self, authenticated_client, workspace, provider):
        account = _account(workspace)
        discord = Discord(get_old=(404, {"message": "Unknown Webhook", "code": 10015}))
        with_provider, with_http = _with_discord(discord, provider)
        with with_provider, with_http:
            response = authenticated_client.get(_settings_url(workspace, account))

        assert response.status_code == 200
        assert "connection was removed in Discord" in response.content.decode()

    def test_the_page_is_only_for_discord_accounts_in_this_workspace(self, authenticated_client, workspace):
        other = _account(workspace, platform="bluesky", account_platform_id="did:plc:x")
        assert authenticated_client.get(_settings_url(workspace, other)).status_code == 404

    def test_it_needs_a_login(self, client, workspace):
        account = _account(workspace)
        response = client.get(_settings_url(workspace, account))
        assert response.status_code == 302
        assert "login" in response.url


class TestSendTest:
    def test_sends_one_silent_message(self, authenticated_client, workspace, provider):
        account = _account(workspace)
        discord = Discord()
        with_provider, with_http = _with_discord(discord, provider)
        with with_provider, with_http:
            response = authenticated_client.post(_settings_url(workspace, account, "discord_send_test"))

        assert response.url == _settings_url(workspace, account)
        (sent,) = discord.sent("POST", OLD_URL)
        assert sent["json"]["content"] == TEST_MESSAGE
        assert sent["json"]["flags"] == 1 << 12
        shown = [str(m) for m in get_messages(response.wsgi_request)]
        assert shown == ["Test message sent. Check the channel in Discord."]

    def test_a_deleted_webhook_says_to_reconnect(self, authenticated_client, workspace, provider):
        account = _account(workspace)
        discord = Discord(post_old=(404, {"message": "Unknown Webhook", "code": 10015}))
        with_provider, with_http = _with_discord(discord, provider)
        with with_provider, with_http:
            response = authenticated_client.post(_settings_url(workspace, account, "discord_send_test"))

        (shown,) = [str(m) for m in get_messages(response.wsgi_request)]
        assert shown.startswith("The test message was not sent.")
        assert "Reconnect" in shown or "reconnect" in shown

    def test_get_is_refused(self, authenticated_client, workspace):
        account = _account(workspace)
        assert authenticated_client.get(_settings_url(workspace, account, "discord_send_test")).status_code == 405


class TestDisconnect:
    def test_disconnecting_deletes_the_webhook(self, authenticated_client, workspace, provider):
        account = _account(workspace)
        assert account.revokes_platform_grant_on_disconnect is True
        discord = Discord()
        url = reverse("social_accounts:disconnect", kwargs={"workspace_id": workspace.id, "account_id": account.id})
        with (
            patch("apps.social_accounts.views._get_provider_for_platform", return_value=provider),
            patch.object(httpx.Client, "request", side_effect=discord),
        ):
            response = authenticated_client.post(url)

        assert response.status_code in (200, 302)
        assert len(discord.sent("DELETE", OLD_URL)) == 1


class TestAccountCard:
    def test_a_channel_shows_its_server_and_a_settings_link(self, authenticated_client, workspace):
        account = _account(workspace)
        html = authenticated_client.get(
            reverse("social_accounts:list", kwargs={"workspace_id": workspace.id})
        ).content.decode()

        assert "#announcements" in html
        assert "@Acme Community" not in html
        assert _settings_url(workspace, account) in html
        assert "Channel settings" in html

    def test_an_unnamed_channel_offers_to_be_named(self, authenticated_client, workspace):
        _account(workspace, account_name="Acme Community", account_handle="")
        html = authenticated_client.get(
            reverse("social_accounts:list", kwargs={"workspace_id": workspace.id})
        ).content.decode()
        assert "Name this channel" in html
