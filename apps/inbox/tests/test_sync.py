"""The inbox sync engine suppresses first-sync history but never the first real message."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from apps.inbox.models import InboxMessage
from apps.inbox.tasks import _YOUTUBE_ROUTINE_POLLS, InboxSyncEngine
from apps.social_accounts.models import SocialAccount
from providers.exceptions import APIError, QuotaExceededError, TokenExpiredError
from providers.instagram import InstagramProvider
from providers.types import OAuthTokens
from providers.youtube import YouTubeMessageBatch


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    # In use, so its channels poll on their comment tier, not the daily one an
    # unused workspace gets (``apps.inbox.youtube_cadence``).
    return Workspace.objects.create(name="Sync WS", organization=organization, last_used_at=timezone.now())


@pytest.fixture
def connected_account(db, workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="instagram",
        account_platform_id="ig-sync-1",
        account_name="Sync Test",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


def _msg(message_id, *, minutes_ago=0, text="hello"):
    """A minimal stand-in for the message objects providers return."""
    return SimpleNamespace(
        platform_message_id=message_id,
        sender_name="Sender",
        sender_id="sender-1",
        text=text,
        message_type=InboxMessage.MessageType.DM,
        timestamp=timezone.now() - timedelta(minutes=minutes_ago),
        extra={},
    )


@pytest.mark.django_db
def test_first_sync_suppresses_old_backlog_then_notifies_new(connected_account):
    with patch("apps.inbox.tasks.get_provider") as get_provider:
        provider = get_provider.return_value

        # First-ever sync pulls an OLD historical backlog -> seed it silently.
        provider.get_messages.return_value = [_msg("h1", minutes_ago=1440), _msg("h2", minutes_ago=2880)]
        with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
            InboxSyncEngine().sync_all()
        assert InboxMessage.objects.filter(social_account=connected_account).count() == 2
        notify_new.assert_not_called()

        # Once the account has history, a genuinely new message notifies.
        provider.get_messages.return_value = [_msg("n1", minutes_ago=0)]
        with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
            InboxSyncEngine().sync_all()
        notify_new.assert_called_once()


@pytest.mark.django_db
def test_first_message_on_quiet_account_still_notifies(connected_account):
    # Regression: a long-quiet account has no prior messages, so last_msg is None
    # and it's still the "first sync" — but its first genuinely-recent message must
    # alert, not be silently swallowed as if it were backlog.
    with patch("apps.inbox.tasks.get_provider") as get_provider:
        get_provider.return_value.get_messages.return_value = [_msg("first", minutes_ago=0)]
        with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
            InboxSyncEngine().sync_all()
        notify_new.assert_called_once()


@pytest.mark.parametrize("comments_fail", [False, True])
def test_instagram_poll_continuation_survives_a_fresh_worker(connected_account, comments_fail):
    connected_account.webhook_target_id = "page-1"
    connected_account.oauth_access_token = "page-token"
    connected_account.save()
    calls = []

    def request(method, url, **kwargs):
        after = kwargs["params"].get("after")
        calls.append((url, after))
        if url.endswith("/conversations"):
            data = {"data": [{"id": "busy"}, {"id": "later"}]}
        elif url.endswith("/busy/messages"):
            page = int(after or "0")
            data = {"data": []}
            if page < 99:
                data["paging"] = {"next": "https://untrusted/token", "cursors": {"after": str(page + 1)}}
        else:
            data = {
                "data": [
                    {
                        "id": "later-dm",
                        "from": {"id": "customer"},
                        "created_time": timezone.now().isoformat(),
                        "message": "Question",
                    }
                ]
            }
        return SimpleNamespace(json=lambda: data)

    def factory(platform, credentials):
        instance = InstagramProvider(credentials)
        instance._fetch_media_comments = MagicMock(return_value=[])
        if comments_fail:
            instance._fetch_media_comments.side_effect = APIError("comment grant rejected", status_code=403)
        instance._request = MagicMock(side_effect=request)
        return instance

    with patch("apps.inbox.tasks.get_provider", side_effect=factory):
        InboxSyncEngine().sync_all()
        connected_account.refresh_from_db()
        assert connected_account.instagram_dm_poll_state["message_after"] == "99"
        assert not InboxMessage.objects.filter(social_account=connected_account).exists()
        with patch.object(InboxSyncEngine, "_notify_new_message"):
            InboxSyncEngine().sync_all()

    connected_account.refresh_from_db()
    assert connected_account.instagram_dm_poll_state == {}
    # Each poll first lists the newest chats, then resumes the half-read one.
    assert calls[100][0].endswith("/conversations")
    assert calls[101][0].endswith("/busy/messages")
    assert calls[101][1] == "99"
    assert InboxMessage.objects.filter(social_account=connected_account, platform_message_id="later-dm").exists()


@pytest.mark.parametrize("failure_mode", ["dm_failed", "import_failed"])
def test_instagram_failed_poll_keeps_previous_continuation(connected_account, failure_mode):
    from providers.meta_messaging import InstagramMessageBatch

    previous = {"conversations": ["retry-this-page"]}
    connected_account.instagram_dm_poll_state = previous
    connected_account.save()
    batch = InstagramMessageBatch([_msg("comment-or-dm")], poll_state=None if failure_mode == "dm_failed" else {})
    instance = MagicMock()
    instance.get_messages.return_value = batch
    engine = InboxSyncEngine()
    with patch("apps.inbox.tasks.get_provider", return_value=instance):
        if failure_mode == "import_failed":
            with (
                patch.object(engine, "_upsert_message", side_effect=RuntimeError("storage failed")),
                pytest.raises(RuntimeError, match="storage failed"),
            ):
                engine._sync_account(connected_account)
        else:
            with patch.object(engine, "_notify_new_message"):
                engine._sync_account(connected_account)
    connected_account.refresh_from_db()
    assert connected_account.instagram_dm_poll_state == previous


@pytest.mark.django_db
def test_mastodon_sync_passes_per_account_instance_url(workspace):
    # Regression: sync used to call get_provider(platform) with no credentials, so the
    # federated MastodonProvider got instance_url="" and built scheme-less URLs like
    # "/api/v1/notifications" -> httpx.UnsupportedProtocol. The account's instance_url
    # must reach the provider. is_safe_url is patched so the SSRF check stays hermetic
    # (it does a real DNS lookup otherwise).
    from apps.social_accounts.models import MastodonAppRegistration

    # Persisted so sync_all() picks it up; referenced only via the DB query.
    SocialAccount.objects.create(
        workspace=workspace,
        platform="mastodon",
        account_platform_id="masto-1",
        account_name="Masto Test",
        instance_url="https://mastodon.social",
        oauth_access_token="tok",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    MastodonAppRegistration.objects.create(
        instance_url="https://mastodon.social",
        client_id="cid",
        client_secret="csecret",
    )

    with (
        patch("apps.inbox.tasks.get_provider") as get_provider,
        patch("apps.common.validators.is_safe_url", return_value=True),
    ):
        get_provider.return_value.get_messages.return_value = []
        InboxSyncEngine().sync_all()

    get_provider.assert_called_once()
    platform, credentials = get_provider.call_args.args
    assert platform == "mastodon"
    assert credentials["instance_url"] == "https://mastodon.social"


def _comment(message_id, *, post_id="", minutes_ago=0):
    return SimpleNamespace(
        platform_message_id=message_id,
        sender_name="Commenter",
        sender_id="user-9",
        text="Nice post",
        message_type=InboxMessage.MessageType.COMMENT,
        timestamp=timezone.now() - timedelta(minutes=minutes_ago),
        extra={"stored_post_id": post_id} if post_id else {},
    )


def _youtube_account(workspace, *, expires_in=None):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="youtube",
        account_platform_id="yt-sync-1",
        account_name="YouTube Sync Test",
        oauth_access_token="old-token",
        oauth_refresh_token="refresh-token",
        token_expires_at=timezone.now() + expires_in if expires_in is not None else None,
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


@pytest.mark.django_db
def test_youtube_inbox_preflight_refresh_does_not_queue_analytics_backfill(workspace):
    account = _youtube_account(workspace, expires_in=timedelta(minutes=2))
    provider = MagicMock()
    provider.refresh_token.return_value = OAuthTokens(access_token="fresh-token", expires_in=3600)
    provider.get_messages.return_value = []

    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        patch("apps.analytics.tasks.backfill_account_analytics") as backfill,
    ):
        InboxSyncEngine().sync_all()

    account.refresh_from_db()
    assert account.oauth_access_token == "fresh-token"
    provider.refresh_token.assert_called_once_with("refresh-token")
    provider.get_messages.assert_called_once()
    kwargs = provider.get_messages.call_args.kwargs
    assert (kwargs["access_token"], kwargs["since"], kwargs["deep"]) == ("fresh-token", None, False)
    assert kwargs["channel_id"] == "yt-sync-1"
    backfill.assert_not_called()


@pytest.mark.django_db
def test_youtube_inbox_token_with_headroom_is_not_refreshed(workspace):
    _youtube_account(workspace, expires_in=timedelta(minutes=50))
    provider = MagicMock()
    provider.get_messages.return_value = []

    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    provider.refresh_token.assert_not_called()
    provider.get_messages.assert_called_once()
    kwargs = provider.get_messages.call_args.kwargs
    assert (kwargs["access_token"], kwargs["since"], kwargs["deep"]) == ("old-token", None, False)
    assert kwargs["channel_id"] == "yt-sync-1"


@pytest.mark.django_db
def test_youtube_inbox_unknown_expiry_refreshes_after_rejection_and_upserts_once(workspace):
    account = _youtube_account(workspace)
    provider = MagicMock()
    provider.refresh_token.return_value = OAuthTokens(access_token="fresh-token", expires_in=3600)
    provider.get_messages.side_effect = [
        TokenExpiredError("secret response", status_code=401, raw_response={"error": {"status": "UNAUTHENTICATED"}}),
        [_comment("recovered-comment")],
    ]

    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        patch.object(InboxSyncEngine, "_notify_new_message"),
    ):
        InboxSyncEngine().sync_all()

    assert provider.get_messages.call_count == 2
    assert provider.get_messages.call_args.kwargs["access_token"] == "fresh-token"
    assert provider.refresh_token.call_count == 1
    assert InboxMessage.objects.filter(social_account=account, platform_message_id="recovered-comment").count() == 1


@pytest.mark.django_db
def test_youtube_inbox_uses_token_rotated_by_another_worker(workspace):
    account = _youtube_account(workspace)
    provider = MagicMock()

    def get_messages(*, access_token, since, deep=False, **_quota_kwargs):
        if access_token == "old-token":
            SocialAccount.objects.filter(pk=account.pk).update(oauth_access_token="rotated-token")
            raise TokenExpiredError("expired", status_code=401)
        return []

    provider.get_messages.side_effect = get_messages
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    assert [call.kwargs["access_token"] for call in provider.get_messages.call_args_list] == [
        "old-token",
        "rotated-token",
    ]
    provider.refresh_token.assert_not_called()


@pytest.mark.django_db
def test_youtube_inbox_permanent_refresh_refusal_requests_health_check(workspace, caplog):
    _youtube_account(workspace)
    provider = MagicMock()
    provider.get_messages.side_effect = TokenExpiredError("expired", status_code=401)
    provider.refresh_token.side_effect = APIError(
        "secret response", status_code=400, raw_response={"error": "invalid_grant"}
    )

    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        patch("apps.inbox.tasks._queue_health_check") as health,
    ):
        InboxSyncEngine().sync_all()

    health.assert_called_once()
    assert provider.get_messages.call_count == 1
    assert provider.refresh_token.call_count == 1
    assert "secret response" not in caplog.text


@pytest.mark.django_db
def test_youtube_inbox_transient_refresh_failure_does_not_request_reconnect(workspace):
    _youtube_account(workspace)
    provider = MagicMock()
    provider.get_messages.side_effect = TokenExpiredError("expired", status_code=401)
    provider.refresh_token.side_effect = APIError("gateway", status_code=503)

    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        patch("apps.inbox.tasks._queue_health_check") as health,
    ):
        InboxSyncEngine().sync_all()

    health.assert_not_called()
    assert provider.get_messages.call_count == 1
    assert provider.refresh_token.call_count == 1


@pytest.mark.django_db
def test_youtube_inbox_stops_after_refreshed_token_is_rejected(workspace):
    _youtube_account(workspace)
    provider = MagicMock()
    provider.get_messages.side_effect = TokenExpiredError("expired", status_code=401)
    provider.refresh_token.return_value = OAuthTokens(access_token="fresh-token", expires_in=3600)

    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        patch("apps.inbox.tasks._queue_health_check") as health,
    ):
        InboxSyncEngine().sync_all()

    assert provider.get_messages.call_count == 2
    assert provider.refresh_token.call_count == 1
    health.assert_called_once()


@pytest.mark.django_db
def test_youtube_inbox_repeated_poll_upserts_without_duplicate_notification(workspace):
    account = _youtube_account(workspace)
    provider = MagicMock()
    provider.get_messages.return_value = [_comment("same-comment")]

    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        patch.object(InboxSyncEngine, "_notify_new_message") as notify_new,
    ):
        InboxSyncEngine().sync_all()
        InboxSyncEngine().sync_all()

    assert InboxMessage.objects.filter(social_account=account, platform_message_id="same-comment").count() == 1
    notify_new.assert_called_once()


@pytest.mark.django_db
def test_mastodon_503_does_not_stop_other_accounts(workspace):
    SocialAccount.objects.create(
        workspace=workspace,
        platform="mastodon",
        account_platform_id="masto-sync-1",
        account_name="Mastodon Sync Test",
        oauth_access_token="mastodon-token",
    )
    instagram = SocialAccount.objects.create(
        workspace=workspace,
        platform="instagram",
        account_platform_id="ig-sync-2",
        account_name="Instagram Sync Test",
        oauth_access_token="instagram-token",
    )
    mastodon_provider = MagicMock()
    mastodon_provider.get_messages.side_effect = APIError("upstream unavailable", status_code=503)
    instagram_provider = MagicMock()
    instagram_provider.get_messages.return_value = [_msg("still-polled")]

    with (
        patch("apps.publisher.engine._resolve_publish_credentials", return_value={}),
        patch(
            "apps.inbox.tasks.get_provider",
            side_effect={"mastodon": mastodon_provider, "instagram": instagram_provider}.get,
        ),
        patch.object(InboxSyncEngine, "_notify_new_message"),
    ):
        InboxSyncEngine().sync_all()

    assert InboxMessage.objects.filter(social_account=instagram, platform_message_id="still-polled").exists()


@pytest.mark.django_db
def test_a_polled_comment_links_to_the_post_it_belongs_to(connected_account):
    from apps.composer.models import PlatformPost, Post

    post = Post.objects.create(workspace=connected_account.workspace, caption="hi")
    platform_post = PlatformPost.objects.create(
        post=post,
        social_account=connected_account,
        status=PlatformPost.Status.PUBLISHED,
        platform_post_id="post-1",
    )

    with patch("apps.inbox.tasks.get_provider") as get_provider:
        get_provider.return_value.get_messages.return_value = [
            _comment("c1", post_id="post-1"),
            _comment("c2", post_id="post-unknown"),
            _comment("c3"),
        ]
        InboxSyncEngine().sync_all()

    assert InboxMessage.objects.get(platform_message_id="c1").related_post_id == platform_post.id
    assert InboxMessage.objects.get(platform_message_id="c2").related_post_id is None
    assert InboxMessage.objects.get(platform_message_id="c3").related_post_id is None


@pytest.mark.django_db
def test_a_comment_backlog_is_silent_on_an_account_that_already_has_dms(connected_account):
    """The day comment polling starts working, an account with months of DM
    history is not 'first sync' — but its whole comment backlog arrives at once
    and would notify every owner and manager for each one."""
    InboxMessage.objects.create(
        workspace=connected_account.workspace,
        social_account=connected_account,
        platform_message_id="old-dm",
        message_type=InboxMessage.MessageType.DM,
        sender_name="Someone",
        body="an old dm",
        received_at=timezone.now() - timedelta(days=30),
    )

    with patch("apps.inbox.tasks.get_provider") as get_provider:
        provider = get_provider.return_value
        provider.get_messages.return_value = [_comment("old-comment", minutes_ago=1440)]
        with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
            InboxSyncEngine().sync_all()

        assert InboxMessage.objects.filter(platform_message_id="old-comment").exists()
        notify_new.assert_not_called()

        # Once comments are established, a genuinely new one notifies.
        provider.get_messages.return_value = [_comment("new-comment", minutes_ago=0)]
        with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
            InboxSyncEngine().sync_all()
        notify_new.assert_called_once()


# ---------------------------------------------------------------------------
# Quota discipline
#
# YouTube's Data API grants 10,000 units a DAY to the whole OAuth client, so
# what the inbox spends is taken from the same pool analytics and reconnecting
# draw on (uploads have a bucket of their own). Every test below pins one of the three things that stop
# this poller spending it: the breaker, the per-platform floor, and the sweep
# that makes the floor affordable.
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_quota_blocked_credential_is_not_polled(workspace):
    """A block already recorded means no request at all — not one to be refused."""
    from apps.common.quota import credential_key, trip_quota_block

    _youtube_account(workspace)
    provider = MagicMock()
    provider.credentials = {"client_id": "shared-client"}
    trip_quota_block(
        "youtube",
        credential_key(provider.credentials),
        "data",
        until=timezone.now() + timedelta(hours=6),
        reason="daily quota exhausted",
    )

    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    provider.get_messages.assert_not_called()


@pytest.mark.django_db
def test_a_quota_refusal_trips_the_block_for_the_next_run(workspace):
    """One refusal has to stand the whole pass down, not just this account.

    Without it the next cycle five minutes later spends another doomed request,
    which is how one exhausted hour used to become an exhausted day.
    """
    from apps.analytics.models import ProviderQuotaBlock

    _youtube_account(workspace)
    resets_at = timezone.now() + timedelta(hours=9)
    provider = MagicMock()
    provider.credentials = {"client_id": "shared-client"}
    provider.get_messages.side_effect = QuotaExceededError(
        "YouTube daily quota exhausted (data API)",
        resets_at=resets_at,
        quota_scope="data",
        status_code=403,
    )

    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    block = ProviderQuotaBlock.objects.get(platform="youtube", quota_scope="data")
    assert block.blocked_until == resets_at


@pytest.mark.django_db
def test_a_quota_refusal_does_not_stamp_the_poll_clock(workspace):
    """The breaker holds this account back now; the poll clock must not outlast it."""
    account = _youtube_account(workspace)
    provider = MagicMock()
    provider.credentials = {"client_id": "shared-client"}
    provider.get_messages.side_effect = QuotaExceededError(
        "exhausted", resets_at=timezone.now() + timedelta(hours=2), quota_scope="data", status_code=403
    )

    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    account.refresh_from_db()
    assert account.inbox_last_polled_at is None


@pytest.mark.django_db
def test_youtube_is_not_repolled_inside_its_platform_floor(workspace):
    """The cycle runs every 5 minutes; YouTube opts out of most of those passes."""
    account = _youtube_account(workspace)
    account.inbox_last_polled_at = timezone.now() - timedelta(minutes=10)
    account.inbox_last_deep_sweep_at = timezone.now()
    account.save(update_fields=["inbox_last_polled_at", "inbox_last_deep_sweep_at"])

    provider = MagicMock()
    provider.credentials = {}
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    provider.get_messages.assert_not_called()


def _with_comments(account, count, *, days_ago=1):
    InboxMessage.objects.bulk_create(
        InboxMessage(
            workspace=account.workspace,
            social_account=account,
            platform_message_id=f"tier-{account.pk}-{i}",
            sender_name="Commenter",
            body="hi",
            message_type=InboxMessage.MessageType.COMMENT,
            received_at=timezone.now() - timedelta(days=days_ago),
        )
        for i in range(count)
    )


def _sync_youtube(account, *, minutes_since_poll, provider=None):
    account.inbox_last_polled_at = timezone.now() - timedelta(minutes=minutes_since_poll)
    account.inbox_last_deep_sweep_at = timezone.now()
    account.save(update_fields=["inbox_last_polled_at", "inbox_last_deep_sweep_at"])
    if provider is None:
        provider = MagicMock()
        provider.credentials = {}
        provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()
    return provider


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("comments", "interval_minutes"),
    [(301, 30), (300, 60), (31, 60), (30, 180), (6, 180), (5, 360), (1, 360), (0, 720)],
)
def test_youtube_polls_on_the_tier_of_its_last_30_days_of_comments(workspace, comments, interval_minutes):
    account = _youtube_account(workspace)
    _with_comments(account, comments)
    assert not _sync_youtube(account, minutes_since_poll=interval_minutes - 5).get_messages.called
    assert _sync_youtube(account, minutes_since_poll=interval_minutes + 5).get_messages.called
    account.refresh_from_db()
    assert account.inbox_last_polled_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_comments_older_than_30_days_do_not_count_toward_the_tier(workspace):
    account = _youtube_account(workspace)
    _with_comments(account, 400, days_ago=31)
    assert not _sync_youtube(account, minutes_since_poll=60).get_messages.called


@pytest.mark.django_db
def test_an_unused_workspace_polls_daily_and_skips_the_deep_sweep(workspace):
    workspace.last_used_at = timezone.now() - timedelta(days=31)
    workspace.save(update_fields=["last_used_at"])
    account = _youtube_account(workspace)
    _with_comments(account, 500)
    assert not _sync_youtube(account, minutes_since_poll=23 * 60).get_messages.called

    account.inbox_last_deep_sweep_at = timezone.now() - timedelta(days=8)
    account.inbox_last_polled_at = timezone.now() - timedelta(hours=25)
    account.save(update_fields=["inbox_last_deep_sweep_at", "inbox_last_polled_at"])
    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()
    assert provider.get_messages.call_args.kwargs["deep"] is False


@pytest.mark.django_db
def test_a_workspace_never_opened_counts_as_unused(workspace):
    workspace.last_used_at = None
    workspace.save(update_fields=["last_used_at"])
    account = _youtube_account(workspace)
    _with_comments(account, 500)
    assert not _sync_youtube(account, minutes_since_poll=60).get_messages.called


@pytest.mark.django_db
def test_inbox_use_through_the_api_keeps_a_workspace_in_use(workspace):
    from apps.api_keys.models import ApiKeyUsageHourly

    workspace.last_used_at = None
    workspace.save(update_fields=["last_used_at"])
    ApiKeyUsageHourly.objects.create(
        actor="oauth:someone",
        hour_start=timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(days=3),
        action="mcp.tools/call:list_inbox_messages",
        status_code=200,
        count=1,
        last_seen_at=timezone.now(),
        workspace=workspace,
    )
    account = _youtube_account(workspace)
    _with_comments(account, 500)
    assert _sync_youtube(account, minutes_since_poll=35).get_messages.called


@pytest.mark.django_db
def test_a_channel_that_just_published_polls_at_least_every_three_hours(workspace):
    from apps.composer.models import PlatformPost, Post

    workspace.last_used_at = None
    workspace.save(update_fields=["last_used_at"])
    account = _youtube_account(workspace)
    PlatformPost.objects.create(
        post=Post.objects.create(workspace=workspace, caption="New video"),
        social_account=account,
        platform_post_id="new-video",
        status="published",
        published_at=timezone.now() - timedelta(hours=5),
    )
    assert not _sync_youtube(account, minutes_since_poll=170).get_messages.called
    assert _sync_youtube(account, minutes_since_poll=185).get_messages.called


def _caught_up_channel(workspace, *, newest_hours_ago=6):
    """A channel whose history is imported, with its newest stored comment ``newest_hours_ago``."""
    account = _youtube_account(workspace)
    account.inbox_last_deep_sweep_at = timezone.now()
    account.save(update_fields=["inbox_last_deep_sweep_at"])
    held = timezone.now() - timedelta(hours=newest_hours_ago)
    InboxMessage.objects.create(
        workspace=workspace,
        social_account=account,
        platform_message_id="stored-newest",
        sender_name="Viewer",
        body="hi",
        message_type=InboxMessage.MessageType.COMMENT,
        received_at=held,
    )
    return account, held


def _youtube_provider(*batches):
    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.side_effect = list(batches)
    return provider


def _poll_due(account, provider):
    """One inbox cycle with ``account`` due, then the account as it was saved."""
    account.refresh_from_db()
    account.inbox_last_polled_at = timezone.now() - timedelta(days=1)
    account.save(update_fields=["inbox_last_polled_at"])
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()
    account.refresh_from_db()
    return account


def _walk(account):
    return (
        account.inbox_routine_cursor,
        account.inbox_routine_since,
        account.inbox_routine_polls,
        account.inbox_routine_newest,
    )


def _calls(provider):
    return [(c.kwargs["since"], c.kwargs.get("page_token")) for c in provider.get_messages.call_args_list]


@pytest.mark.django_db
def test_a_capped_routine_poll_resumes_from_the_same_since_then_lets_it_go(workspace):
    account, held = _caught_up_channel(workspace)
    provider = _youtube_provider(
        YouTubeMessageBatch([_comment("burst-newest", minutes_ago=1)], next_page_token="page-5"),
        YouTubeMessageBatch([_comment("burst-middle", minutes_ago=120)], next_page_token="page-10"),
        YouTubeMessageBatch([_comment("burst-oldest", minutes_ago=300)]),
        YouTubeMessageBatch([]),
        YouTubeMessageBatch([]),
    )

    _poll_due(account, provider)
    newest = InboxMessage.objects.get(social_account=account, platform_message_id="burst-newest").received_at
    # Read from the newest stored comment now, the next poll would skip the
    # comments between it and the burst.
    assert _walk(account) == ("page-5", held, 1, newest)
    _poll_due(account, provider)
    _poll_due(account, provider)
    assert _walk(account) == ("", None, 0, newest)
    _poll_due(account, provider)
    _poll_due(account, provider)

    assert _calls(provider) == [
        (held, None),
        (held, "page-5"),
        (held, "page-10"),
        (newest, None),
        # Read once from the walk's first poll; then from the newest stored again.
        (newest, None),
    ]
    assert _walk(account) == ("", None, 0, None)


@pytest.mark.django_db
def test_after_a_walk_a_newer_reply_on_an_older_page_does_not_raise_the_since(workspace):
    """Pages run by top-level comment time: a late page can hold a reply newer than the first page."""
    account, held = _caught_up_channel(workspace)
    provider = _youtube_provider(
        YouTubeMessageBatch([_comment("top-new", minutes_ago=60)], next_page_token="page-5"),
        YouTubeMessageBatch([_comment("reply-on-old-thread", minutes_ago=1)]),
        YouTubeMessageBatch([]),
    )
    for _ in range(3):
        _poll_due(account, provider)
    first = InboxMessage.objects.get(social_account=account, platform_message_id="top-new").received_at
    assert _calls(provider)[2] == (first, None)


@pytest.mark.django_db
def test_a_capped_first_poll_of_an_empty_channel_still_resumes(workspace):
    account = _youtube_account(workspace)
    account.inbox_last_deep_sweep_at = timezone.now()
    account.save(update_fields=["inbox_last_deep_sweep_at"])
    provider = _youtube_provider(
        YouTubeMessageBatch([_comment("burst-newest", minutes_ago=1)], next_page_token="page-5"),
        YouTubeMessageBatch([]),
    )
    _poll_due(account, provider)
    assert account.inbox_routine_polls == 1
    _poll_due(account, provider)
    assert _calls(provider) == [(None, None), (None, "page-5")]


@pytest.mark.django_db
def test_a_capped_routine_poll_gives_up_after_its_last_poll(workspace):
    account, held = _caught_up_channel(workspace)
    provider = _youtube_provider(
        *(YouTubeMessageBatch([], next_page_token=f"page-{5 * (n + 1)}") for n in range(_YOUTUBE_ROUTINE_POLLS))
    )
    for _ in range(_YOUTUBE_ROUTINE_POLLS - 1):
        _poll_due(account, provider)
    assert account.inbox_routine_since == held
    _poll_due(account, provider)

    assert provider.get_messages.call_count == _YOUTUBE_ROUTINE_POLLS
    assert _walk(account)[:3] == ("", None, 0)


@pytest.mark.django_db
def test_a_resumed_poll_that_fails_starts_again_from_the_top_with_the_same_since(workspace):
    account, held = _caught_up_channel(workspace)
    provider = _youtube_provider(
        YouTubeMessageBatch([_comment("burst-newest", minutes_ago=1)], next_page_token="page-5"),
        APIError("invalid page token", status_code=400),
        YouTubeMessageBatch([], next_page_token="page-5"),
    )
    _poll_due(account, provider)
    _poll_due(account, provider)
    assert _walk(account)[:3] == ("", held, 2)
    _poll_due(account, provider)

    assert _calls(provider) == [(held, None), (held, "page-5"), (held, None)]
    assert _walk(account)[:3] == ("page-5", held, 3)


@pytest.mark.django_db
def test_a_resumed_poll_that_fails_for_another_reason_resumes_from_the_same_page(workspace):
    account, held = _caught_up_channel(workspace)
    provider = _youtube_provider(
        YouTubeMessageBatch([_comment("burst-newest", minutes_ago=1)], next_page_token="page-5"),
        APIError("backend error", status_code=503),
        YouTubeMessageBatch([]),
    )
    for _ in range(3):
        _poll_due(account, provider)

    assert _calls(provider) == [(held, None), (held, "page-5"), (held, "page-5")]
    assert _walk(account)[:3] == ("", None, 0)


@pytest.mark.django_db
def test_failed_polls_count_against_the_walk(workspace):
    account, held = _caught_up_channel(workspace)
    provider = _youtube_provider(
        YouTubeMessageBatch([_comment("burst-newest", minutes_ago=1)], next_page_token="page-5"),
        *(APIError("invalid page token", status_code=400) for _ in range(_YOUTUBE_ROUTINE_POLLS)),
    )
    for _ in range(_YOUTUBE_ROUTINE_POLLS):
        _poll_due(account, provider)
    assert _walk(account)[:3] == ("", None, 0)


@pytest.mark.django_db
def test_a_channel_catching_up_on_a_capped_poll_keeps_the_floor(workspace):
    account = _youtube_account(workspace)
    account.inbox_routine_cursor = "page-5"
    account.inbox_routine_since = timezone.now() - timedelta(hours=6)
    account.inbox_routine_polls = 1
    account.save(update_fields=["inbox_routine_cursor", "inbox_routine_since", "inbox_routine_polls"])
    # No comments: 12 hours between polls, but for the catch-up.
    assert _sync_youtube(account, minutes_since_poll=35).get_messages.called


@pytest.mark.django_db
def test_the_first_comment_on_an_imported_channel_is_news_however_old(workspace):
    account = _youtube_account(workspace)
    account.inbox_last_deep_sweep_at = timezone.now() - timedelta(days=1)
    account.save(update_fields=["inbox_last_deep_sweep_at"])
    provider = _youtube_provider(YouTubeMessageBatch([_comment("first", minutes_ago=5 * 60)]))
    with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
        _poll_due(account, provider)
    notify_new.assert_called_once()


@pytest.mark.django_db
def test_a_deep_sweeps_old_find_on_an_imported_channel_does_not_notify(workspace):
    workspace.last_used_at = timezone.now()
    workspace.save(update_fields=["last_used_at"])
    account = _youtube_account(workspace)
    account.inbox_last_deep_sweep_at = timezone.now() - timedelta(days=8)
    account.save(update_fields=["inbox_last_deep_sweep_at"])
    provider = _youtube_provider(YouTubeMessageBatch([_comment("late-reply", minutes_ago=3 * 24 * 60)]))
    with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
        _poll_due(account, provider)
    assert provider.get_messages.call_args.kwargs.get("deep") is True
    notify_new.assert_not_called()


@pytest.mark.django_db
def test_opening_the_inbox_polls_a_quiet_channel_now(workspace):
    from apps.inbox.tasks import sync_workspace_inbox_now

    account = _youtube_account(workspace)
    account.inbox_last_polled_at = timezone.now() - timedelta(minutes=15)
    account.inbox_last_deep_sweep_at = timezone.now() - timedelta(days=8)
    account.save(update_fields=["inbox_last_polled_at", "inbox_last_deep_sweep_at"])
    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        sync_workspace_inbox_now.now(str(workspace.pk))
    provider.get_messages.assert_called_once()
    # Its poll stamps the clock the routine cycle waits on, so a walk that is
    # due advances here: read more often than its interval, a channel would
    # otherwise never sweep.
    assert provider.get_messages.call_args.kwargs["deep"] is True


@pytest.mark.django_db
def test_opening_the_inbox_advances_one_history_walk_per_run(workspace):
    from apps.inbox.tasks import sync_workspace_inbox_now

    for n in range(2):
        SocialAccount.objects.create(
            workspace=workspace,
            platform="youtube",
            account_platform_id=f"yt-walk-{n}",
            account_name=f"Walk {n}",
            oauth_access_token="token",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
            inbox_last_polled_at=timezone.now() - timedelta(minutes=15),
            inbox_last_deep_sweep_at=timezone.now() - timedelta(days=8),
        )
    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        sync_workspace_inbox_now.now(str(workspace.pk))
    assert sorted(c.kwargs["deep"] for c in provider.get_messages.call_args_list) == [False, True]


@pytest.mark.django_db
def test_opening_the_inbox_again_within_ten_minutes_polls_nothing(workspace):
    from apps.inbox.tasks import request_inbox_sync, sync_workspace_inbox_now

    account = _youtube_account(workspace)
    account.inbox_last_polled_at = timezone.now() - timedelta(minutes=5)
    account.save(update_fields=["inbox_last_polled_at"])
    provider = MagicMock()
    provider.credentials = {}
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        sync_workspace_inbox_now.now(str(workspace.pk))
    provider.get_messages.assert_not_called()
    with patch("apps.inbox.tasks.sync_workspace_inbox_now") as queued:
        request_inbox_sync(workspace.pk)
    queued.assert_not_called()


@pytest.mark.django_db
def test_opening_the_inbox_queues_one_sync_for_a_due_channel(workspace):
    from apps.inbox.tasks import request_inbox_sync

    _youtube_account(workspace)
    with patch("apps.inbox.tasks.sync_workspace_inbox_now") as queued:
        request_inbox_sync(workspace.pk)
    queued.assert_called_once_with(str(workspace.pk), None, False, priority=10, remove_existing_tasks=True)


@pytest.mark.django_db
def test_an_api_read_syncs_only_the_channels_it_names(workspace):
    from apps.inbox.tasks import request_inbox_sync, sync_workspace_inbox_now

    named = _youtube_account(workspace)
    SocialAccount.objects.create(
        workspace=workspace,
        platform="youtube",
        account_platform_id="yt-other",
        account_name="Other",
        oauth_access_token="token",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    with patch("apps.inbox.tasks.sync_workspace_inbox_now") as queued:
        request_inbox_sync(workspace.pk, account_ids=[named.pk], respect_cap=True)
    queued.assert_called_once_with(str(workspace.pk), [str(named.pk)], True, priority=10, remove_existing_tasks=True)

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        sync_workspace_inbox_now.now(str(workspace.pk), [str(named.pk)], True)
    provider.get_messages.assert_called_once()


def _metered_provider(units):
    provider = MagicMock()
    provider.credentials = {"client_id": "fictional-client"}
    provider.get_messages.return_value = []
    provider.last_call_quota_units = units
    return provider


@pytest.mark.django_db
def test_routine_polls_stop_at_the_daily_inbox_cap_and_resume_after_the_reset(workspace, settings):
    from apps.common import quota
    from providers.google_errors import next_google_quota_reset

    settings.INBOX_YOUTUBE_DAILY_UNITS = 10
    account = _youtube_account(workspace)
    _with_comments(account, 500)
    key = quota.credential_key({"client_id": "fictional-client"})

    provider = _sync_youtube(account, minutes_since_poll=35, provider=_metered_provider(12))
    provider.get_messages.assert_called_once()
    assert quota.spent_today("youtube", key, "inbox") == 12

    provider = _sync_youtube(account, minutes_since_poll=35, provider=_metered_provider(1))
    provider.get_messages.assert_not_called()

    # The next quota day starts at midnight Pacific with nothing booked.
    tomorrow = next_google_quota_reset() + timedelta(minutes=1)
    assert quota.spent_today("youtube", key, "inbox", now=tomorrow) == 0


@pytest.mark.django_db
def test_opening_the_inbox_is_not_held_by_the_daily_cap(workspace, settings):
    from apps.common import quota
    from apps.inbox.tasks import sync_workspace_inbox_now

    settings.INBOX_YOUTUBE_DAILY_UNITS = 10
    _youtube_account(workspace)
    quota.book_spend("youtube", quota.credential_key({"client_id": "fictional-client"}), "inbox", 50)
    provider = _metered_provider(3)
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        sync_workspace_inbox_now.now(str(workspace.pk))
    provider.get_messages.assert_called_once()


@pytest.mark.django_db
def test_an_api_or_mcp_read_is_held_by_the_daily_cap(workspace, settings):
    from apps.common import quota
    from apps.inbox.tasks import sync_workspace_inbox_now

    settings.INBOX_YOUTUBE_DAILY_UNITS = 10
    _youtube_account(workspace)
    quota.book_spend("youtube", quota.credential_key({"client_id": "fictional-client"}), "inbox", 50)
    provider = _metered_provider(3)
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        sync_workspace_inbox_now.now(str(workspace.pk), None, True)
    provider.get_messages.assert_not_called()


def test_the_quota_day_turns_at_midnight_pacific():
    from datetime import UTC, datetime

    from apps.common.quota import google_quota_day

    # 07:59 UTC on 17 Dec is 23:59 PST on 16 Dec; 08:00 is the next day.
    assert str(google_quota_day(datetime(2026, 12, 17, 7, 59, tzinfo=UTC))) == "2026-12-16"
    assert str(google_quota_day(datetime(2026, 12, 17, 8, 0, tzinfo=UTC))) == "2026-12-17"
    # Summer time: the day turns at 07:00 UTC.
    assert str(google_quota_day(datetime(2026, 7, 1, 6, 59, tzinfo=UTC))) == "2026-06-30"
    assert str(google_quota_day(datetime(2026, 7, 1, 7, 0, tzinfo=UTC))) == "2026-07-01"


@pytest.mark.django_db
@pytest.mark.parametrize(("minutes_ago", "polled"), [(10, False), (170, False), (190, True)])
def test_linkedin_company_page_has_its_own_platform_floor(workspace, minutes_ago, polled):
    """A Page poll costs up to 7 LinkedIn requests; the Development tier allows 100 per member a day."""
    SocialAccount.objects.create(
        workspace=workspace,
        platform="linkedin_company",
        account_platform_id="98765",
        account_name="LinkedIn Page Floor Test",
        oauth_access_token="li-token",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        inbox_last_polled_at=timezone.now() - timedelta(minutes=minutes_ago),
    )
    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []

    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    assert provider.get_messages.called is polled


@pytest.mark.django_db
def test_a_platform_without_a_floor_keeps_the_five_minute_cadence(connected_account):
    """The floor is YouTube's problem, not everyone's."""
    connected_account.inbox_last_polled_at = timezone.now() - timedelta(minutes=5)
    connected_account.save(update_fields=["inbox_last_polled_at"])

    with patch("apps.inbox.tasks.get_provider") as get_provider:
        get_provider.return_value.get_messages.return_value = []
        InboxSyncEngine().sync_all()

    get_provider.return_value.get_messages.assert_called_once()


@pytest.mark.django_db
def test_a_stale_account_gets_the_deep_sweep(workspace):
    """The weekly walk is what finds a reply older than the routine poll's lookback."""
    account = _youtube_account(workspace)
    account.inbox_last_deep_sweep_at = timezone.now() - timedelta(days=8)
    account.save(update_fields=["inbox_last_deep_sweep_at"])

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    assert provider.get_messages.call_args.kwargs["deep"] is True
    account.refresh_from_db()
    assert account.inbox_last_deep_sweep_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_a_freshly_connected_account_does_not_immediately_deep_sweep(workspace):
    """The first poll already imports the backlog; sweeping would buy the same pages twice."""
    account = _youtube_account(workspace)
    assert account.inbox_last_deep_sweep_at is None

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    assert provider.get_messages.call_args.kwargs["deep"] is False
    account.refresh_from_db()
    # The first successful poll is the baseline the weekly clock runs from.
    assert account.inbox_last_deep_sweep_at is not None


@pytest.mark.django_db
def test_a_recently_swept_account_is_not_swept_again(workspace):
    account = _youtube_account(workspace)
    account.inbox_last_deep_sweep_at = timezone.now() - timedelta(days=2)
    account.save(update_fields=["inbox_last_deep_sweep_at"])

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    assert provider.get_messages.call_args.kwargs["deep"] is False


def _stored_comment(account, message_id, *, parent_id=None):
    extra = {"video_id": "vid1", "comment_id": message_id}
    if parent_id:
        extra["parent_id"] = parent_id
    return InboxMessage.objects.create(
        workspace=account.workspace,
        social_account=account,
        platform_message_id=message_id,
        sender_name="Viewer",
        body="hi",
        message_type=InboxMessage.MessageType.COMMENT,
        received_at=timezone.now() - timedelta(hours=1),
        extra=extra,
    )


@pytest.mark.django_db
def test_youtube_routine_poll_uses_the_stored_channel_and_skips_reply_counts(workspace):
    """The stored id spares a ``channels.list`` unit per poll; only history walks need reply counts."""
    account = _youtube_account(workspace)
    account.inbox_last_deep_sweep_at = timezone.now() - timedelta(days=2)
    account.save(update_fields=["inbox_last_deep_sweep_at"])
    _stored_comment(account, "top-1")

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    kwargs = provider.get_messages.call_args.kwargs
    assert kwargs["channel_id"] == "yt-sync-1"
    assert kwargs["since"] is not None
    assert "stored_reply_counts" not in kwargs


@pytest.mark.django_db
def test_youtube_poll_without_a_stored_channel_falls_back_to_the_lookup(workspace):
    account = _youtube_account(workspace)
    SocialAccount.objects.filter(pk=account.pk).update(account_platform_id="")

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    assert "channel_id" not in provider.get_messages.call_args.kwargs


@pytest.mark.django_db
def test_youtube_deep_sweep_looks_up_stored_reply_counts_per_thread(workspace, settings):
    # Swept moments ago, in this calendar month, with a zero-length interval:
    # due again, but not the month's full walk — whatever day the suite runs.
    settings.INBOX_DEEP_SWEEP_SECONDS = 0
    account = _youtube_account(workspace)
    account.inbox_last_deep_sweep_at = timezone.now()
    account.save(update_fields=["inbox_last_deep_sweep_at"])
    _stored_comment(account, "top-1")
    _stored_comment(account, "reply-1", parent_id="top-1")
    _stored_comment(account, "reply-2", parent_id="top-1")
    _stored_comment(account, "reply-3", parent_id="top-2")
    _stored_comment(account, "reply-4", parent_id="top-3")

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    kwargs = provider.get_messages.call_args.kwargs
    assert kwargs["deep"] is True
    # Only the threads asked about, so a capped walk never loads the whole history.
    assert kwargs["stored_reply_counts"](["top-1", "top-2", "unknown"]) == {"top-1": 2, "top-2": 1}


@pytest.mark.django_db
def test_the_first_deep_sweep_of_a_month_fetches_every_reply_thread(workspace):
    """A count can match by coincidence (one deleted, one added); a monthly full walk bounds that."""
    account = _youtube_account(workspace)
    account.inbox_last_deep_sweep_at = timezone.now() - timedelta(days=40)
    account.save(update_fields=["inbox_last_deep_sweep_at"])

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    kwargs = provider.get_messages.call_args.kwargs
    assert kwargs["deep"] is True
    assert "stored_reply_counts" not in kwargs


def _last_month_sweep():
    """A completed sweep on the 15th of an earlier calendar month, whatever today is."""
    return (timezone.now() - timedelta(days=40)).replace(day=15, hour=12, minute=0, second=0, microsecond=0)


@pytest.mark.django_db
def test_the_full_walk_reaches_back_to_the_last_full_walk(workspace):
    """Keeping last week's cutoff would fetch a skipped reply only to drop it as too old."""
    account = _youtube_account(workspace)
    last_sweep = _last_month_sweep()
    account.inbox_last_deep_sweep_at = last_sweep
    account.save(update_fields=["inbox_last_deep_sweep_at"])

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    assert provider.get_messages.call_args.kwargs["since"] == last_sweep.replace(day=1, hour=0)


@pytest.mark.django_db
def test_a_reply_skipped_by_a_weekly_sweep_is_recovered_by_the_monthly_walk(workspace):
    """End to end: one reply deleted upstream and one added keeps the count equal.

    The weekly sweep skips the thread on that count, and the reply, posted
    before the last sweep, would fall behind its cutoff for good. The month's
    full walk must both fetch the thread and still emit the reply.
    """
    from providers.youtube import YouTubeProvider

    account = _youtube_account(workspace)
    last_sweep = _last_month_sweep()
    account.inbox_last_deep_sweep_at = last_sweep
    account.save(update_fields=["inbox_last_deep_sweep_at"])
    _stored_comment(account, "top-old")
    # Three stored replies, one of them since deleted on YouTube: the count still reads 3.
    for reply_id in ("embedded", "kept", "deleted-upstream"):
        _stored_comment(account, reply_id, parent_id="top-old")

    def stamp(moment):
        return moment.isoformat().replace("+00:00", "Z")

    def reply(reply_id, published):
        return {
            "id": reply_id,
            "snippet": {
                "publishedAt": stamp(published),
                "authorDisplayName": f"author-{reply_id}",
                "textDisplay": f"text-{reply_id}",
                "authorChannelId": {"value": f"chan-{reply_id}"},
            },
        }

    thread = {
        "snippet": {
            "totalReplyCount": 3,
            "topLevelComment": {
                "id": "top-old",
                "snippet": {
                    "publishedAt": stamp(last_sweep - timedelta(days=60)),
                    "videoId": "vid1",
                    "authorDisplayName": "viewer",
                    "textDisplay": "first",
                    "authorChannelId": {"value": "chan-top"},
                },
            },
        },
        "replies": {"comments": [reply("embedded", last_sweep - timedelta(days=30))]},
    }
    missed = reply("missed", last_sweep - timedelta(days=2))

    def respond(method, url, **kwargs):
        response = MagicMock()
        if url.endswith("/commentThreads"):
            response.json.return_value = {"items": [thread]}
        else:
            response.json.return_value = {
                "items": [reply("embedded", last_sweep - timedelta(days=30)), reply("kept", last_sweep), missed]
            }
        return response

    provider = YouTubeProvider()
    with (
        patch.object(YouTubeProvider, "_request", side_effect=respond) as request,
        patch("apps.inbox.tasks.get_provider", return_value=provider),
    ):
        InboxSyncEngine().sync_all()

    assert any(call.args[1].endswith("/comments") for call in request.call_args_list)
    recovered = InboxMessage.objects.get(social_account=account, platform_message_id="missed")
    assert recovered.extra["parent_id"] == "top-old"


@pytest.mark.django_db
def test_youtube_initial_history_call_also_saves_quota(workspace):
    """The resumable first import is the second call of a cycle; it must not lose either saving."""
    account = _youtube_account(workspace)
    account.inbox_initial_backfill_cursor = "history-page-3"
    account.save(update_fields=["inbox_initial_backfill_cursor"])
    _stored_comment(account, "top-1")

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = YouTubeMessageBatch([])
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    routine, history = (call.kwargs for call in provider.get_messages.call_args_list)
    assert routine["since"] is not None
    assert routine["channel_id"] == "yt-sync-1"
    assert "stored_reply_counts" not in routine
    assert history["since"] is None
    assert history["page_token"] == "history-page-3"
    assert history["channel_id"] == "yt-sync-1"
    # No later walk reaches back far enough to recover a skip made here.
    assert "stored_reply_counts" not in history


@pytest.mark.django_db
def test_the_cycle_reports_what_it_spent(workspace, caplog):
    """The number that answers "how close is today to 10,000?".

    Per-cycle rather than per-account because a cycle figure multiplies
    straight out to a daily one — which is the question worth asking, and the
    one nobody could answer the first time the budget ran dry.
    """
    import logging

    _youtube_account(workspace)
    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    provider.last_call_quota_units = 4

    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        caplog.at_level(logging.INFO, logger="apps.inbox.tasks"),
    ):
        InboxSyncEngine().sync_all()

    assert any("Inbox cycle quota spend: youtube=4" in r.getMessage() for r in caplog.records), [
        r.getMessage() for r in caplog.records
    ]


@pytest.mark.django_db
def test_a_platform_that_meters_nothing_is_not_tallied(connected_account, caplog):
    """last_call_quota_units defaults to 0, so those platforms never appear."""
    import logging

    with (
        patch("apps.inbox.tasks.get_provider") as get_provider,
        caplog.at_level(logging.INFO, logger="apps.inbox.tasks"),
    ):
        get_provider.return_value.get_messages.return_value = []
        get_provider.return_value.last_call_quota_units = 0
        InboxSyncEngine().sync_all()

    assert not any("quota spend" in r.getMessage() for r in caplog.records)


@pytest.mark.django_db
def test_a_failed_poll_still_counts_the_pages_it_bought(workspace, caplog):
    """A tally that only counted successes would understate the worst days."""
    import logging

    _youtube_account(workspace)
    provider = MagicMock()
    provider.credentials = {}
    provider.last_call_quota_units = 3
    provider.get_messages.side_effect = APIError("boom", status_code=500)

    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        caplog.at_level(logging.INFO, logger="apps.inbox.tasks"),
    ):
        InboxSyncEngine().sync_all()

    assert any("Inbox cycle quota spend: youtube=3" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# What the routine poll's early exit leaves behind
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_sweep_asks_for_the_window_since_the_last_sweep(workspace):
    """Not the newest-message high-water mark, which would filter out its whole point.

    The sweep exists to find what the early exit missed — by definition older
    than the newest message already imported. Reusing that mark as ``since``
    would drop exactly those messages after paying for the full walk, leaving a
    sweep that costs everything and recovers nothing.
    """
    account = _youtube_account(workspace)
    swept_at = timezone.now() - timedelta(days=8)
    account.inbox_last_deep_sweep_at = swept_at
    account.save(update_fields=["inbox_last_deep_sweep_at"])
    # A message imported an hour ago, so the high-water mark is recent.
    InboxMessage.objects.create(
        workspace=workspace,
        social_account=account,
        platform_message_id="recent",
        sender_name="S",
        body="hi",
        message_type=InboxMessage.MessageType.COMMENT,
        received_at=timezone.now() - timedelta(hours=1),
    )

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    kwargs = provider.get_messages.call_args.kwargs
    assert kwargs["deep"] is True
    assert kwargs["since"] == swept_at


@pytest.mark.django_db
def test_only_one_account_is_swept_per_cycle(workspace):
    """Every account's baseline is stamped within a few cycles, so they come due together."""
    stale = timezone.now() - timedelta(days=8)
    for i in range(3):
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="youtube",
            account_platform_id=f"yt-sweep-{i}",
            account_name=f"Channel {i}",
            oauth_access_token="tok",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
            inbox_last_deep_sweep_at=stale,
        )
        assert account.pk

    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.return_value = []
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    deep_calls = [c for c in provider.get_messages.call_args_list if c.kwargs.get("deep")]
    assert len(deep_calls) == 1
    assert provider.get_messages.call_count == 3


@pytest.mark.django_db
def test_a_failed_first_poll_does_not_claim_the_history_was_swept(workspace):
    """Otherwise a brand-new account waits a week for a walk that never happened."""
    account = _youtube_account(workspace)
    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.side_effect = APIError("boom", status_code=500)

    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()

    account.refresh_from_db()
    assert account.inbox_last_deep_sweep_at is None
    # The poll clock still moves: a platform that just refused us is not one to
    # come back to in five minutes.
    assert account.inbox_last_polled_at is not None


@pytest.mark.django_db
def test_the_tally_is_reset_once_per_account_not_once_per_call(workspace, caplog):
    """The provider accumulates across calls, so the inbox owns the reset.

    Accumulating is what keeps the YouTube auth retry's first attempt in the
    tally — a per-call counter reported only the retry. The cost of that is
    that somebody has to zero it, and the unit of work is one account's poll.
    """
    import logging

    for i in range(2):
        SocialAccount.objects.create(
            workspace=workspace,
            platform="youtube",
            account_platform_id=f"yt-tally-{i}",
            account_name=f"Channel {i}",
            oauth_access_token="tok",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
            inbox_last_deep_sweep_at=timezone.now(),
        )

    provider = MagicMock()
    provider.credentials = {}
    provider.last_call_quota_units = 0
    provider.get_messages.side_effect = lambda **kw: (
        setattr(provider, "last_call_quota_units", provider.last_call_quota_units + 3),
        [],
    )[1]
    provider.reset_quota_counter.side_effect = lambda: setattr(provider, "last_call_quota_units", 0)

    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        caplog.at_level(logging.INFO, logger="apps.inbox.tasks"),
    ):
        InboxSyncEngine().sync_all()

    records = caplog.records

    # 3 + 3, not 3 + 6: without the per-account reset the second account would
    # be billed for the first one's pages as well.
    assert any("Inbox cycle quota spend: youtube=6" in r.getMessage() for r in records), [
        r.getMessage() for r in records
    ]


@pytest.mark.django_db
def test_first_youtube_import_continues_after_page_cap(workspace):
    account = _youtube_account(workspace)
    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.side_effect = [
        YouTubeMessageBatch([_comment("recent")], "page-6"),
        YouTubeMessageBatch([]),  # Routine poll on the next cycle.
        YouTubeMessageBatch([_comment("older", minutes_ago=10_000)]),
    ]

    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()
        account.refresh_from_db()
        assert account.inbox_initial_backfill_cursor == "page-6"
        assert account.inbox_last_deep_sweep_at is None
        started_at = account.inbox_initial_backfill_started_at

        account.inbox_last_polled_at = timezone.now() - timedelta(minutes=45)
        account.save(update_fields=["inbox_last_polled_at"])
        with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
            InboxSyncEngine().sync_all()
        notify_new.assert_not_called()

    account.refresh_from_db()
    assert provider.get_messages.call_args_list[2].kwargs["page_token"] == "page-6"
    assert InboxMessage.objects.filter(social_account=account, platform_message_id="older").exists()
    assert account.inbox_initial_backfill_cursor == ""
    assert account.inbox_last_deep_sweep_at == started_at


@pytest.mark.django_db
def test_deep_sweep_resumes_and_uses_start_as_next_baseline(workspace):
    account = _youtube_account(workspace)
    previous_baseline = timezone.now() - timedelta(days=8)
    account.inbox_last_deep_sweep_at = previous_baseline
    account.save(update_fields=["inbox_last_deep_sweep_at"])
    provider = MagicMock()
    provider.credentials = {}
    provider.get_messages.side_effect = [YouTubeMessageBatch([], "page-51"), YouTubeMessageBatch([])]

    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        InboxSyncEngine().sync_all()
        account.refresh_from_db()
        assert account.inbox_last_deep_sweep_at == previous_baseline
        assert account.inbox_deep_sweep_cursor == "page-51"
        sweep_started_at = account.inbox_deep_sweep_started_at

        account.inbox_last_polled_at = timezone.now() - timedelta(minutes=45)
        account.save(update_fields=["inbox_last_polled_at"])
        InboxSyncEngine().sync_all()

    account.refresh_from_db()
    assert provider.get_messages.call_args_list[1].kwargs["page_token"] == "page-51"
    assert account.inbox_last_deep_sweep_at == sweep_started_at
    assert account.inbox_deep_sweep_cursor == ""


def _linkedin_comment(comment_id, *, minutes_ago=0, text="Great post"):
    return SimpleNamespace(
        platform_message_id=comment_id,
        sender_name="Customer",
        sender_id="urn:li:person:customer",
        text=text,
        message_type=InboxMessage.MessageType.COMMENT,
        timestamp=timezone.now() - timedelta(minutes=minutes_ago),
        extra={"post_urn": "urn:li:share:555", "comment_urn": comment_id},
    )


@pytest.mark.django_db
@pytest.mark.parametrize("platform", ["linkedin_personal", "linkedin_company"])
def test_a_linkedin_comment_stored_under_its_numeric_id_is_rekeyed_not_duplicated(workspace, user, platform):
    """Comments imported before the poll keyed on the comment URN keep their row.

    Matching the URN alone would create a second, unread copy and leave the
    replies, status and assignment on the old row.
    """
    account = SocialAccount.objects.create(
        workspace=workspace,
        platform=platform,
        account_platform_id="98765",
        account_name="LinkedIn Rekey Test",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    old = InboxMessage.objects.create(
        workspace=workspace,
        social_account=account,
        platform_message_id="7400000000000000001",
        sender_name="Customer",
        body="Great post",
        message_type=InboxMessage.MessageType.COMMENT,
        received_at=timezone.now() - timedelta(days=2),
        status=InboxMessage.Status.RESOLVED,
        assigned_to=user,
        extra={"post_urn": "urn:li:share:555", "comment_urn": "7400000000000000001"},
    )
    urn = "urn:li:comment:(urn:li:activity:999,7400000000000000001)"

    with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
        InboxSyncEngine()._upsert_message(account, _linkedin_comment(urn, minutes_ago=2 * 24 * 60))

    rows = InboxMessage.objects.filter(social_account=account)
    assert list(rows.values_list("id", flat=True)) == [old.id]
    old.refresh_from_db()
    assert old.platform_message_id == urn
    assert old.extra["comment_urn"] == urn
    assert old.status == InboxMessage.Status.RESOLVED
    assert old.assigned_to == user
    notify_new.assert_not_called()


@pytest.mark.django_db
def test_numeric_ids_are_only_rekeyed_for_linkedin(workspace, connected_account):
    """Another platform's message whose id happens to be that number is not touched."""
    InboxMessage.objects.create(
        workspace=workspace,
        social_account=connected_account,
        platform_message_id="7400000000000000001",
        sender_name="Sender",
        body="hello",
        message_type=InboxMessage.MessageType.COMMENT,
        received_at=timezone.now(),
    )

    InboxSyncEngine()._upsert_message(
        connected_account, _linkedin_comment("urn:li:comment:(urn:li:activity:9,7400000000000000001)")
    )

    assert sorted(
        InboxMessage.objects.filter(social_account=connected_account).values_list("platform_message_id", flat=True)
    ) == ["7400000000000000001", "urn:li:comment:(urn:li:activity:9,7400000000000000001)"]
