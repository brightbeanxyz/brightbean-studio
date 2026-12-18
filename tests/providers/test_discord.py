"""Tests for the Discord provider.

The provider is exercised for real, with only ``httpx.Client.request`` stubbed,
so the request shapes below are the ones Discord would receive.
"""

import copy
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from apps.social_accounts.error_messages import _is_user_safe, friendly_publish_error
from providers import get_provider, requires_media
from providers.discord import (
    API_BASE,
    FLAG_SUPPRESS_EMBEDS,
    FLAG_SUPPRESS_NOTIFICATIONS,
    WEBHOOK_GONE_MESSAGE,
    DiscordProvider,
    WebhookRef,
    clean_webhook_name,
    guild_icon_url,
)
from providers.exceptions import APIError, OAuthError, PublishError, RateLimitError, TokenExpiredError
from providers.types import OAuthTokens, PublishContent

GUILD = "290926792226357250"
CHANNEL = "345626669224982402"
WEBHOOK = "347114750880120863"
SECRET = "webhook-token-from-discord-for-tests-only"
TOKEN = f"{GUILD}:{CHANNEL}:{WEBHOOK}:{SECRET}"
WEBHOOK_URL = f"{API_BASE}/webhooks/{WEBHOOK}/{SECRET}"

MESSAGE = {"id": "999000111222333444", "channel_id": CHANNEL, "webhook_id": WEBHOOK}


class FakeDiscord:
    """Stands in for ``httpx.Client.request`` and records what was sent."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kwargs):
        # The provider reuses one payload dict across a retry: keep each
        # call's own copy, as Discord would have received it.
        self.calls.append({"method": method, "url": url, **kwargs, "json": copy.deepcopy(kwargs.get("json"))})
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        status, body, *rest = response
        headers = rest[0] if rest else {}
        request = httpx.Request(method, url)
        if body is None:
            return httpx.Response(status, headers=headers, request=request)
        return httpx.Response(status, json=body, headers=headers, request=request)


@pytest.fixture
def provider():
    return DiscordProvider({"client_id": "cid", "client_secret": "csecret"})


def _stub(*responses):
    fake = FakeDiscord(*responses)
    return fake, patch.object(httpx.Client, "request", side_effect=fake)


class TestWebhookRef:
    def test_round_trips(self):
        ref = WebhookRef.parse(TOKEN)
        assert (ref.guild_id, ref.channel_id, ref.webhook_id, ref.token) == (GUILD, CHANNEL, WEBHOOK, SECRET)
        assert ref.encode() == TOKEN
        assert ref.url == WEBHOOK_URL
        assert ref.channel_url == f"https://discord.com/channels/{GUILD}/{CHANNEL}"

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "just-a-token",
            f"{GUILD}:{CHANNEL}:{WEBHOOK}",
            # Anything that could walk the URL path is refused, not requested.
            f"{GUILD}:{CHANNEL}:../../users/@me:{SECRET}",
            f"{GUILD}:{CHANNEL}:{WEBHOOK}:abc/../../oauth2/token?x=aaaaaaaaaaaaaaaaaaaa",
        ],
    )
    def test_refuses_anything_that_is_not_a_webhook(self, value):
        with pytest.raises(TokenExpiredError) as excinfo:
            WebhookRef.parse(value)
        assert excinfo.value.retryable is False

    def test_missing_ids_only_cost_the_link(self):
        ref = WebhookRef.parse(f"::{WEBHOOK}:{SECRET}")
        assert ref.url == WEBHOOK_URL
        assert ref.channel_url == ""


class TestMetadata:
    def test_registered_and_text_only_posts_are_allowed(self):
        assert isinstance(get_provider("discord", {}), DiscordProvider)
        assert requires_media("discord") is False

    def test_limits(self, provider):
        assert provider.max_caption_length == 2000

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("  Acme   News ", "Acme News"),
            ("Acme Discord", ""),
            ("clyde", ""),
            ("", ""),
            ("x" * 120, "x" * 80),
        ],
    )
    def test_clean_webhook_name(self, raw, expected):
        assert clean_webhook_name(raw) == expected

    def test_guild_icon_url(self):
        assert guild_icon_url(GUILD, "a_1b2c") == f"https://cdn.discordapp.com/icons/{GUILD}/a_1b2c.png?size=128"
        assert guild_icon_url(GUILD, None) == ""
        assert guild_icon_url(GUILD, "../x") == ""


class TestOAuth:
    def test_auth_url_asks_for_a_webhook_and_the_server_list(self, provider):
        url = urlparse(provider.get_auth_url("https://app.example/social-accounts/callback/discord/", "state-1"))
        query = parse_qs(url.query)
        assert f"{url.scheme}://{url.netloc}{url.path}" == "https://discord.com/oauth2/authorize"
        assert query["response_type"] == ["code"]
        assert query["client_id"] == ["cid"]
        assert query["scope"] == ["webhook.incoming guilds"]
        assert query["state"] == ["state-1"]
        assert query["redirect_uri"] == ["https://app.example/social-accounts/callback/discord/"]

    def test_exchange_code_keeps_the_webhook_and_nothing_else(self, provider):
        grant = {
            "token_type": "Bearer",
            "access_token": "user-token",
            "scope": "webhook.incoming guilds",
            "expires_in": 604800,
            "refresh_token": "user-refresh",
            "webhook": {"id": WEBHOOK, "token": SECRET, "channel_id": CHANNEL, "guild_id": GUILD, "name": "App"},
        }
        fake, stub = _stub((200, grant))
        with stub:
            tokens = provider.exchange_code("the-code", "https://app.example/cb")

        assert tokens.access_token == TOKEN
        # A webhook does not expire and cannot be refreshed. Storing Discord's
        # 7-day user token as either would have the account flagged as expiring.
        assert tokens.refresh_token is None
        assert tokens.expires_in is None
        sent = fake.calls[0]
        assert sent["method"] == "POST"
        assert sent["url"] == f"{API_BASE}/oauth2/token"
        assert sent["data"] == {
            "grant_type": "authorization_code",
            "code": "the-code",
            "redirect_uri": "https://app.example/cb",
            "client_id": "cid",
            "client_secret": "csecret",
        }

    def test_exchange_code_without_a_webhook_is_an_oauth_error(self, provider):
        _fake, stub = _stub((200, {"access_token": "user-token", "scope": "guilds"}))
        with stub, pytest.raises(OAuthError):
            provider.exchange_code("the-code", "https://app.example/cb")

    def test_exchange_code_refused(self, provider):
        _fake, stub = _stub((400, {"error": "invalid_grant"}))
        with stub, pytest.raises(OAuthError):
            provider.exchange_code("bad", "https://app.example/cb")

    def test_profile_from_grant_is_named_after_the_server(self, provider):
        tokens = OAuthTokens(access_token=TOKEN, raw_response={"access_token": "user-token"})
        guilds = [{"id": "1", "name": "Other"}, {"id": GUILD, "name": "Acme Community", "icon": "abc123"}]
        fake, stub = _stub((200, guilds))
        with stub:
            profile = provider.profile_from_grant(tokens)

        assert profile.platform_id == CHANNEL
        assert profile.name == "Acme Community"
        assert profile.handle is None
        assert profile.avatar_url == f"https://cdn.discordapp.com/icons/{GUILD}/abc123.png?size=128"
        assert profile.extra["guild_name"] == "Acme Community"
        assert fake.calls[0]["url"] == f"{API_BASE}/users/@me/guilds"
        assert fake.calls[0]["headers"]["Authorization"] == "Bearer user-token"

    def test_profile_from_grant_survives_a_failed_server_lookup(self, provider):
        tokens = OAuthTokens(access_token=TOKEN, raw_response={"access_token": "user-token"})
        _fake, stub = _stub((401, {"message": "401: Unauthorized", "code": 0}))
        with stub:
            profile = provider.profile_from_grant(tokens)

        assert profile.platform_id == CHANNEL
        assert profile.name == "Discord server"
        assert profile.avatar_url is None
        # Lets the caller tell the placeholder from a real name.
        assert profile.extra["guild_name"] == ""


class TestProfile:
    def test_get_profile_checks_the_webhook_and_names_nothing(self, provider):
        webhook = {"id": WEBHOOK, "name": "Acme", "avatar": "hash1", "channel_id": CHANNEL, "guild_id": GUILD}
        fake, stub = _stub((200, webhook))
        with stub:
            profile = provider.get_profile(TOKEN)

        assert fake.calls[0]["method"] == "GET"
        assert fake.calls[0]["url"] == WEBHOOK_URL
        assert "Authorization" not in fake.calls[0]["headers"]
        assert profile.platform_id == CHANNEL
        # Empty on purpose: the health check keeps the stored name and avatar
        # when these come back empty, and they are the channel's, not the webhook's.
        assert profile.name == ""
        assert profile.handle is None
        assert profile.avatar_url is None
        assert profile.extra["webhook_name"] == "Acme"

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (404, {"message": "Unknown Webhook", "code": 10015}),
            (401, {"message": "Invalid Webhook Token", "code": 50027}),
        ],
    )
    def test_a_deleted_webhook_asks_for_a_reconnect(self, provider, status, body):
        _fake, stub = _stub((status, body))
        with stub, pytest.raises(TokenExpiredError) as excinfo:
            provider.get_profile(TOKEN)
        assert excinfo.value.retryable is False
        assert excinfo.value.status_code == status

    @pytest.mark.parametrize(
        "response",
        [
            (503, {"message": "upstream"}),
            (429, {"message": "You are being rate limited.", "retry_after": 3.2}),
            httpx.ConnectError("no route"),
        ],
    )
    def test_an_outage_does_not_fail_the_health_check(self, provider, response):
        """The health check marks an account broken on any error, for good."""
        _fake, stub = _stub(response)
        with stub:
            profile = provider.get_profile(TOKEN)
        assert profile.platform_id == CHANNEL
        assert profile.name == ""

    def test_a_refusal_fails_the_health_check(self, provider):
        _fake, stub = _stub((403, {"message": "Missing Access", "code": 50001}))
        with stub, pytest.raises(APIError):
            provider.get_profile(TOKEN)

    def test_an_outage_is_still_an_error_to_a_direct_read(self, provider):
        _fake, stub = _stub((503, {"message": "upstream"}))
        with stub, pytest.raises(APIError) as excinfo:
            provider.get_webhook(TOKEN)
        assert excinfo.value.status_code == 503

    def test_update_webhook_sets_name_and_picture(self, provider):
        fake, stub = _stub((200, {"id": WEBHOOK, "name": "Acme News"}))
        with stub:
            provider.update_webhook(TOKEN, name="  Acme   News ", avatar=b"\x89PNG\r\n\x1a\nrest")

        sent = fake.calls[0]
        assert sent["method"] == "PATCH"
        assert sent["url"] == WEBHOOK_URL
        assert sent["json"]["name"] == "Acme News"
        assert sent["json"]["avatar"].startswith("data:image/png;base64,")

    def test_update_webhook_refuses_a_name_discord_would_refuse(self, provider):
        fake, stub = _stub((200, {}))
        with stub, pytest.raises(ValueError, match="does not allow that name"):
            provider.update_webhook(TOKEN, name="My Discord Bot")
        assert fake.calls == []

    @pytest.mark.parametrize(
        ("response", "expected"),
        [
            ((204, None), True),
            ((404, {"message": "Unknown Webhook", "code": 10015}), True),
            ((500, {"message": "boom"}), False),
        ],
    )
    def test_revoke_token_deletes_the_webhook(self, provider, response, expected):
        fake, stub = _stub(response)
        with stub:
            assert provider.revoke_token(TOKEN) is expected
        assert fake.calls[0]["method"] == "DELETE"
        assert fake.calls[0]["url"] == WEBHOOK_URL

    def test_revoke_token_with_a_broken_credential_is_false_not_an_error(self, provider):
        assert provider.revoke_token("garbage") is False

    def test_fetch_image_only_talks_to_discords_cdn(self, provider):
        fake, stub = _stub((200, None))
        with stub:
            assert provider.fetch_image("https://example.com/icon.png") is None
            assert provider.fetch_image("http://169.254.169.254/latest/meta-data") is None
        assert fake.calls == []


class TestPublish:
    def test_text_message(self, provider):
        fake, stub = _stub((200, MESSAGE))
        with stub:
            result = provider.publish_post(TOKEN, PublishContent(text="  Hello **world**\n"))

        sent = fake.calls[0]
        assert sent["method"] == "POST"
        assert sent["url"] == WEBHOOK_URL
        # Without wait=true Discord answers 204 and we would never learn the id.
        assert sent["params"] == {"wait": "true"}
        assert sent["json"] == {"content": "Hello **world**", "allowed_mentions": {"parse": ["users"]}}
        assert result.platform_post_id == MESSAGE["id"]
        assert result.url == f"https://discord.com/channels/{GUILD}/{CHANNEL}/{MESSAGE['id']}"
        assert result.extra["discord_message_url"] == result.url

    def test_options_become_mentions_and_flags(self, provider):
        fake, stub = _stub((200, MESSAGE))
        extra = {"discord_allow_mentions": True, "discord_silent": True, "discord_suppress_embeds": True}
        with stub:
            provider.publish_post(TOKEN, PublishContent(text="@everyone sale", extra=extra))

        payload = fake.calls[0]["json"]
        assert payload["allowed_mentions"] == {"parse": ["users", "roles", "everyone"]}
        assert payload["flags"] == FLAG_SUPPRESS_NOTIFICATIONS | FLAG_SUPPRESS_EMBEDS

    def test_everyone_is_not_pinged_unless_asked(self, provider):
        fake, stub = _stub((200, MESSAGE))
        with stub:
            provider.publish_post(TOKEN, PublishContent(text="@everyone sale"))
        assert fake.calls[0]["json"]["allowed_mentions"] == {"parse": ["users"]}
        assert "flags" not in fake.calls[0]["json"]

    def test_attachments_are_uploaded_with_the_message(self, provider, tmp_path):
        image = tmp_path / "tmpab12cd.PNG"
        image.write_bytes(b"\x89PNG-bytes")
        video = tmp_path / "tmpzz99.mp4"
        video.write_bytes(b"mp4-bytes")
        content = PublishContent(text="Look", media_files=[str(image), str(video)], media_types=["image", "video"])

        seen = {}

        def capture(method, url, **kwargs):
            seen["payload"] = json.loads(kwargs["data"]["payload_json"])
            seen["files"] = {key: (name, handle.read(), mime) for key, (name, handle, mime) in kwargs["files"].items()}
            seen["json"] = kwargs.get("json")
            return httpx.Response(200, json=MESSAGE, request=httpx.Request(method, url))

        with patch.object(httpx.Client, "request", side_effect=capture):
            result = provider.publish_post(TOKEN, content)

        assert seen["json"] is None
        assert seen["payload"]["content"] == "Look"
        assert seen["files"] == {
            "files[0]": ("image-1.png", b"\x89PNG-bytes", "image/png"),
            "files[1]": ("video-2.mp4", b"mp4-bytes", "video/mp4"),
        }
        assert result.platform_post_id == MESSAGE["id"]

    def test_an_attachment_alone_is_a_message(self, provider, tmp_path):
        image = tmp_path / "a.jpg"
        image.write_bytes(b"jpg")
        fake, stub = _stub((200, MESSAGE))
        with stub:
            provider.publish_post(TOKEN, PublishContent(text="", media_files=[str(image)], media_types=["image"]))
        assert json.loads(fake.calls[0]["data"]["payload_json"])["content"] == ""

    @pytest.mark.parametrize(
        ("content", "fragment"),
        [
            (PublishContent(text="x" * 2001), "2,000 characters"),
            (PublishContent(text="hi", media_files=[f"/tmp/{i}.png" for i in range(11)]), "up to 10 attachments"),
            (PublishContent(text="   "), "text or at least one attachment"),
        ],
    )
    def test_posts_discord_would_refuse_never_leave(self, provider, content, fragment):
        fake, stub = _stub((200, MESSAGE))
        with stub, pytest.raises(PublishError) as excinfo:
            provider.publish_post(TOKEN, content)
        assert fragment in str(excinfo.value)
        assert excinfo.value.retryable is False
        assert fake.calls == []

    def test_a_forum_channel_gets_a_thread_titled_from_the_post(self, provider):
        forum_error = (400, {"message": "Webhooks posted to forum channels must have a thread_name", "code": 220001})
        thread_message = {**MESSAGE, "channel_id": "777000111222333444"}
        fake, stub = _stub(forum_error, (200, thread_message))
        with stub:
            result = provider.publish_post(TOKEN, PublishContent(text="Winter sale starts today\nDetails inside"))

        assert len(fake.calls) == 2
        assert "thread_name" not in fake.calls[0]["json"]
        assert fake.calls[1]["json"]["thread_name"] == "Winter sale starts today"
        # The message lives in the new thread, so that is where the link goes.
        assert result.url == f"https://discord.com/channels/{GUILD}/777000111222333444/{MESSAGE['id']}"

    def test_a_forum_thread_prefers_the_posts_title(self, provider):
        forum_error = (400, {"message": "needs thread", "code": 220001})
        fake, stub = _stub(forum_error, (200, MESSAGE))
        with stub:
            provider.publish_post(TOKEN, PublishContent(text="Body text", title="T" * 150))
        assert fake.calls[1]["json"]["thread_name"] == "T" * 100

    def test_a_deleted_webhook_fails_at_once_with_what_to_do(self, provider):
        _fake, stub = _stub((404, {"message": "Unknown Webhook", "code": 10015}))
        with stub, pytest.raises(PublishError) as excinfo:
            provider.publish_post(TOKEN, PublishContent(text="hi"))
        assert str(excinfo.value) == WEBHOOK_GONE_MESSAGE
        assert excinfo.value.retryable is False
        assert friendly_publish_error(excinfo.value) == WEBHOOK_GONE_MESSAGE

    @pytest.mark.parametrize(
        "response",
        [(413, None), (400, {"message": "Request entity too large", "code": 40005})],
    )
    def test_a_file_too_large_says_so(self, provider, response, tmp_path):
        video = tmp_path / "big.mp4"
        video.write_bytes(b"0")
        _fake, stub = _stub(response)
        with stub, pytest.raises(PublishError) as excinfo:
            provider.publish_post(TOKEN, PublishContent(text="hi", media_files=[str(video)], media_types=["video"]))
        assert "too large for this server" in str(excinfo.value)
        assert excinfo.value.retryable is False

    def test_a_forum_that_requires_tags_is_explained(self, provider):
        _fake, stub = _stub((400, {"message": "A tag is required", "code": 40067}))
        with stub, pytest.raises(PublishError) as excinfo:
            provider.publish_post(TOKEN, PublishContent(text="hi"))
        assert "requires a tag" in str(excinfo.value)

    def test_a_rate_limit_carries_discords_wait(self, provider):
        body = {"message": "You are being rate limited.", "retry_after": 1.337, "global": False}
        _fake, stub = _stub((429, body, {"Retry-After": "2"}))
        with stub, pytest.raises(RateLimitError) as excinfo:
            provider.publish_post(TOKEN, PublishContent(text="hi"))
        assert excinfo.value.retry_after == 2
        assert excinfo.value.retryable is True

    def test_a_rate_limit_with_only_a_header(self, provider):
        _fake, stub = _stub((429, None, {"Retry-After": "65"}))
        with stub, pytest.raises(RateLimitError) as excinfo:
            provider.publish_post(TOKEN, PublishContent(text="hi"))
        assert excinfo.value.retry_after == 65

    def test_a_refusal_is_not_retried_but_an_outage_is(self, provider):
        _fake, stub = _stub((400, {"message": "Invalid Form Body", "code": 50035}))
        with stub, pytest.raises(APIError) as refused:
            provider.publish_post(TOKEN, PublishContent(text="hi"))
        assert refused.value.retryable is False

        _fake, stub = _stub((502, None))
        with stub, pytest.raises(APIError) as outage:
            provider.publish_post(TOKEN, PublishContent(text="hi"))
        assert outage.value.retryable is True

    def test_no_answer_is_not_sent_twice(self, provider):
        """Discord may have posted it; a retry could announce the same thing again."""
        _fake, stub = _stub(httpx.ReadTimeout("timed out"))
        with stub, pytest.raises(PublishError) as excinfo:
            provider.publish_post(TOKEN, PublishContent(text="hi"))
        assert excinfo.value.retryable is False
        assert "may or may not have been posted" in str(excinfo.value)

    def test_a_connection_that_never_opened_can_be_retried(self, provider):
        _fake, stub = _stub(httpx.ConnectError("no route"))
        with stub, pytest.raises(httpx.ConnectError):
            provider.publish_post(TOKEN, PublishContent(text="hi"))

    def test_every_message_we_wrote_reaches_the_user_as_written(self, provider, tmp_path):
        """``friendly_publish_error`` only passes through short prose."""
        video = tmp_path / "big.mp4"
        video.write_bytes(b"0")
        with_file = PublishContent(text="hi", media_files=[str(video)], media_types=["video"])
        cases = [
            ((413, None), with_file),
            ((400, {"code": 40067}), PublishContent(text="hi")),
            ((404, {"code": 10015}), PublishContent(text="hi")),
            (httpx.ReadTimeout("timed out"), PublishContent(text="hi")),
        ]
        for response, content in cases:
            _fake, stub = _stub(response)
            with stub, pytest.raises(PublishError) as excinfo:
                provider.publish_post(TOKEN, content)
            assert _is_user_safe(str(excinfo.value)), str(excinfo.value)
            assert friendly_publish_error(excinfo.value) == str(excinfo.value)
