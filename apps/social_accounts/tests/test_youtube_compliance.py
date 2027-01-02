"""Retention boundaries, local deletion, migration compatibility and job races."""

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot, YouTubePeriodReport
from apps.analytics.tasks import _write_post_snapshot
from apps.analytics.youtube_reports import PACIFIC
from apps.composer.models import PlatformPost, Post
from apps.inbox.models import InboxMessage
from apps.inbox.tasks import InboxSyncEngine
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.notifications.models import Notification
from apps.social_accounts.models import SocialAccount, YouTubeRevocation
from apps.social_accounts.views import _create_or_update_account
from apps.social_accounts.youtube_compliance import (
    attempt_revocation,
    check_connection,
    enforce_youtube_retention,
    purge_connection,
    retry_youtube_revocations,
)
from apps.workspaces.models import Workspace
from providers.exceptions import APIError, OAuthError, QuotaExceededError
from providers.types import AccountProfile, OAuthTokens, PostMetrics
from providers.types import InboxMessage as ProviderMessage

pytestmark = pytest.mark.django_db


@pytest.fixture
def channel(organization):
    workspace = Workspace.objects.create(organization=organization, name="Retention")
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="youtube",
        account_platform_id="UCVerify",
        account_name="Channel",
        oauth_access_token="fictional-access",
        oauth_refresh_token="fictional-refresh",
    )


def provider_for(channel):
    provider = Mock()
    provider.credentials = {"client_id": "fictional", "client_secret": "fictional"}
    provider.get_profile.return_value = AccountProfile(
        platform_id=channel.account_platform_id, name="Verified", handle="@verified", follower_count=12
    )
    provider.get_post_metrics_batch.return_value = {}
    provider.get_comments_by_id.return_value = {}
    return provider


def video(channel, *, age=120):
    post = Post.objects.create(workspace=channel.workspace, caption="Original authored content")
    return PlatformPost.objects.create(
        post=post,
        social_account=channel,
        platform_post_id="old-video",
        status="published",
        published_at=timezone.now() - timedelta(days=age),
    )


def comment(channel, *, refreshed=None, identifier="comment-1", video_id="old-video"):
    return InboxMessage.objects.create(
        workspace=channel.workspace,
        social_account=channel,
        platform_message_id=identifier,
        body="API copy",
        sender_name="Sender",
        received_at=timezone.now() - timedelta(days=200),
        api_refreshed_at=refreshed,
        extra={"video_id": video_id},
    )


def test_legacy_authorizer_null_keeps_working_without_reconnect(channel):
    channel.connection_status = "error"
    channel.save(update_fields=["connection_status"])
    check_connection(channel, provider=provider_for(channel))
    channel.refresh_from_db()
    assert channel.youtube_authorized_by_id is None
    assert channel.youtube_authorization_checked_at is not None
    assert channel.connection_status == "connected"
    assert not channel.analytics_needs_reconnect


@pytest.mark.parametrize("day,retained", [(24, True), (28, True), (29, False)])
def test_success_timestamps_control_comment_expiry(channel, day, retained):
    now = timezone.now()
    message = comment(channel, refreshed=now - timedelta(days=day))
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {"old-video": PostMetrics()}
    provider.get_comments_by_id.side_effect = APIError("Temporary failure", status_code=503)
    check_connection(channel, provider=provider, now=now)
    assert InboxMessage.objects.filter(pk=message.pk).exists() is retained
    if day == 24:
        provider.get_comments_by_id.assert_not_called()


def test_refresh_at_day_25_updates_edits_and_removes_old_notification_copies(channel, user):
    now = timezone.now()
    message = comment(channel, refreshed=now - timedelta(days=25))
    notice = Notification.objects.create(
        user=user,
        event_type="new_inbox_message",
        title="Old sender",
        body=message.body,
        data={"message_id": str(message.pk)},
    )
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {"old-video": PostMetrics()}
    provider.get_comments_by_id.return_value = {
        "comment-1": {"textOriginal": "Edited", "authorDisplayName": "Current sender", "videoId": "old-video"}
    }
    check_connection(channel, provider=provider, now=now)
    message.refresh_from_db()
    assert message.body == "Edited"
    assert message.api_refreshed_at == now
    assert not Notification.objects.filter(pk=notice.pk).exists()


def test_deleted_comment_is_removed_after_successful_refresh(channel, user):
    message = comment(channel, refreshed=timezone.now() - timedelta(days=25))
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {"old-video": PostMetrics()}
    check_connection(channel, provider=provider)
    assert not InboxMessage.objects.filter(pk=message.pk).exists()


def test_old_video_is_verified_independently_of_analytics_cutoff(channel):
    old = video(channel, age=400)
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {"old-video": PostMetrics(extra={"reported_metrics": {"views": 0}})}
    check_connection(channel, provider=provider)
    old.refresh_from_db()
    assert old.youtube_video_checked_at is not None
    assert PostInsightsSnapshot.objects.get(platform_post=old, metric_key="views").value == 0
    provider.get_post_metrics_batch.assert_called_once_with("fictional-access", ["old-video"])


def test_a_comment_only_video_is_read_only_when_one_of_its_comments_is_due(channel):
    """A deleted video's comments go in one ``videos.list``, not a comment-by-comment bisection."""
    now = timezone.now()
    fresh = comment(channel, refreshed=now, identifier="fresh", video_id="external-video")
    gone = [
        comment(channel, refreshed=now - timedelta(days=25), identifier=f"gone-{n}", video_id="deleted-video")
        for n in range(3)
    ]
    kept = comment(channel, refreshed=now - timedelta(days=25), identifier="kept", video_id="live-video")
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {"live-video": PostMetrics()}
    provider.get_comments_by_id.return_value = {"kept": {"textOriginal": "still here"}}
    check_connection(channel, provider=provider, now=now)
    provider.get_post_metrics_batch.assert_called_once_with("fictional-access", ["deleted-video", "live-video"])
    provider.get_comments_by_id.assert_called_once_with("fictional-access", ["kept"])
    assert not InboxMessage.objects.filter(pk__in=[m.pk for m in gone]).exists()
    assert InboxMessage.objects.filter(pk__in=[fresh.pk, kept.pk]).count() == 2


def test_a_due_comment_on_a_freshly_confirmed_video_costs_no_video_read(channel):
    now = timezone.now()
    confirmed = video(channel)
    PlatformPost.objects.filter(pk=confirmed.pk).update(youtube_video_checked_at=now - timedelta(days=2))
    comment(channel, refreshed=now - timedelta(days=25))
    provider = provider_for(channel)
    check_connection(channel, provider=provider, now=now)
    provider.get_post_metrics_batch.assert_not_called()


@pytest.mark.parametrize("checked_days_ago,reread", [(1, False), (19, False), (21, True)])
def test_a_video_is_reread_only_once_its_confirmation_is_due(channel, checked_days_ago, reread):
    now = timezone.now()
    old = video(channel, age=400)
    PlatformPost.objects.filter(pk=old.pk).update(youtube_video_checked_at=now - timedelta(days=checked_days_ago))
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {"old-video": PostMetrics()}
    check_connection(channel, provider=provider, now=now)
    assert provider.get_post_metrics_batch.called is reread
    old.refresh_from_db()
    assert (old.youtube_video_checked_at == now) is reread


def _comments(channel, count, *, days, now, prefix="c"):
    InboxMessage.objects.bulk_create(
        InboxMessage(
            workspace=channel.workspace,
            social_account=channel,
            platform_message_id=f"{prefix}{n:03d}",
            body="API copy",
            received_at=now - timedelta(days=200),
            api_refreshed_at=now - timedelta(days=days),
            extra={"video_id": "old-video"},
        )
        for n in range(count)
    )


def _answering(channel, *, units=1):
    """A provider that knows every comment, and counts its units as the real one does."""
    provider = provider_for(channel)
    provider.data_units_spent = 0
    provider.get_post_metrics_batch.return_value = {"old-video": PostMetrics()}

    def answer(token, ids):
        provider.data_units_spent += units
        return {i: {"textOriginal": "Current", "videoId": "old-video"} for i in ids}

    provider.get_comments_by_id.side_effect = answer
    return provider


def test_comments_are_refreshed_early_in_whole_batches_until_the_daily_limit(channel, settings):
    settings.YOUTUBE_RECHECK_DAILY_UNITS = 2
    now = timezone.now()
    _comments(channel, 160, days=10, now=now)
    provider = _answering(channel)
    check_connection(channel, provider=provider, now=now)
    assert [len(call.args[1]) for call in provider.get_comments_by_id.call_args_list] == [50, 50]
    # The same day's next check has no room left; the units are booked.
    check_connection(channel, provider=provider, now=now)
    assert provider.get_comments_by_id.call_count == 2


def test_an_early_batch_that_splits_into_many_calls_stops_the_rest(channel, settings):
    settings.YOUTUBE_RECHECK_DAILY_UNITS = 20
    now = timezone.now()
    _comments(channel, 150, days=10, now=now)
    provider = _answering(channel, units=99)
    check_connection(channel, provider=provider, now=now)
    assert provider.get_comments_by_id.call_count == 1


def test_due_comments_are_refreshed_past_the_daily_limit_and_filled_with_early_ones(channel, settings):
    settings.YOUTUBE_RECHECK_DAILY_UNITS = 0
    now = timezone.now()
    _comments(channel, 60, days=25, now=now, prefix="due")
    _comments(channel, 100, days=10, now=now, prefix="early")
    provider = _answering(channel)
    check_connection(channel, provider=provider, now=now)
    assert [len(call.args[1]) for call in provider.get_comments_by_id.call_args_list] == [50, 50]
    stale = InboxMessage.objects.filter(api_refreshed_at__lt=now)
    assert stale.count() == 60
    assert not stale.filter(platform_message_id__startswith="due").exists()


def test_a_failing_early_batch_never_costs_a_due_comment_its_refresh(channel):
    now = timezone.now()
    _comments(channel, 10, days=25, now=now, prefix="due")
    _comments(channel, 40, days=10, now=now, prefix="fill")
    _comments(channel, 50, days=9, now=now, prefix="early")
    InboxMessage.objects.filter(platform_message_id__startswith="early").update(extra={"video_id": "other-video"})
    provider = _answering(channel)

    def stats(token, ids):
        if "other-video" in ids:
            raise RuntimeError("YouTube is down")
        return {i: PostMetrics() for i in ids}

    provider.get_post_metrics_batch.side_effect = stats
    check_connection(channel, provider=provider, now=now)
    assert not InboxMessage.objects.filter(platform_message_id__startswith="due", api_refreshed_at__lt=now).exists()


def test_a_refresh_keeps_the_overdue_alert_mark(channel):
    now = timezone.now()
    _comments(channel, 1, days=25, now=now)
    InboxMessage.objects.update(extra={"video_id": "old-video", "sla_notified": True})
    check_connection(channel, provider=_answering(channel), now=now)
    message = InboxMessage.objects.get()
    assert message.api_refreshed_at == now
    assert message.extra["sla_notified"] is True


def test_a_few_early_comments_never_buy_a_call(channel):
    now = timezone.now()
    _comments(channel, 49, days=10, now=now)
    provider = _answering(channel)
    check_connection(channel, provider=provider, now=now)
    provider.get_comments_by_id.assert_not_called()


def test_the_daily_run_starts_with_the_oldest_comments(channel, settings):
    settings.YOUTUBE_COMPLIANCE_ENFORCEMENT = True
    now = timezone.now()
    older, silent = (
        SocialAccount.objects.create(workspace=channel.workspace, platform="youtube", account_platform_id=name)
        for name in ("older", "silent")
    )
    _comments(channel, 1, days=5, now=now)
    _comments(older, 1, days=20, now=now)
    with patch("apps.social_accounts.youtube_compliance.check_connection") as check:
        enforce_youtube_retention.now()
    assert [call.args[0].pk for call in check.call_args_list] == [older.pk, channel.pk, silent.pk]


def test_due_video_brings_nearly_due_videos_into_the_same_call(channel):
    now = timezone.now()
    ages = {"due": 21, "nearly": 16, "fresh": 3}
    for platform_post_id, days in ages.items():
        post = Post.objects.create(workspace=channel.workspace, caption=platform_post_id)
        PlatformPost.objects.create(
            post=post,
            social_account=channel,
            platform_post_id=platform_post_id,
            status="published",
            published_at=now - timedelta(days=400),
            youtube_video_checked_at=now - timedelta(days=days),
        )
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {key: PostMetrics() for key in ages}
    check_connection(channel, provider=provider, now=now)
    provider.get_post_metrics_batch.assert_called_once_with("fictional-access", ["due", "nearly"])


def test_nearly_due_videos_only_fill_the_room_left_in_the_last_call(channel):
    now = timezone.now()
    for n in range(51):
        post = Post.objects.create(workspace=channel.workspace, caption=str(n))
        PlatformPost.objects.create(
            post=post,
            social_account=channel,
            platform_post_id=f"{'due' if n < 50 else 'nearly'}-{n:02d}",
            status="published",
            published_at=now - timedelta(days=400),
            youtube_video_checked_at=now - timedelta(days=21 if n < 50 else 16),
        )
    provider = provider_for(channel)
    provider.get_post_metrics_batch.side_effect = lambda token, ids: {i: PostMetrics() for i in ids}
    check_connection(channel, provider=provider, now=now)
    assert provider.get_post_metrics_batch.call_count == 1
    assert all(i.startswith("due") for i in provider.get_post_metrics_batch.call_args.args[1])


def _verified(channel, *, profile_days_ago):
    now = timezone.now()
    SocialAccount.objects.filter(pk=channel.pk).update(
        youtube_profile_refreshed_at=now - timedelta(days=profile_days_ago),
        youtube_authorization_checked_at=now - timedelta(days=1),
    )
    channel.refresh_from_db()
    return now


def test_between_weekly_profile_reads_a_token_refresh_proves_the_grant(channel):
    now = _verified(channel, profile_days_ago=3)
    provider = provider_for(channel)
    provider.refresh_token.return_value = OAuthTokens(access_token="refreshed", expires_in=3600)
    check_connection(channel, provider=provider, now=now)
    provider.get_profile.assert_not_called()
    provider.refresh_token.assert_called_once()
    channel.refresh_from_db()
    assert channel.youtube_authorization_checked_at == now
    assert channel.youtube_profile_refreshed_at == now - timedelta(days=3)
    assert channel.account_name == "Channel"


def test_the_profile_is_read_again_after_a_week(channel):
    now = _verified(channel, profile_days_ago=7)
    provider = provider_for(channel)
    check_connection(channel, provider=provider, now=now)
    provider.get_profile.assert_called_once()
    channel.refresh_from_db()
    assert channel.youtube_profile_refreshed_at == now
    assert channel.account_name == "Verified"


def test_invalid_grant_on_the_proving_refresh_still_purges(channel):
    now = _verified(channel, profile_days_ago=3)
    provider = provider_for(channel)
    provider.refresh_token.side_effect = OAuthError("invalid grant", raw_response={"error": "invalid_grant"})
    check_connection(channel, provider=provider, now=now)
    provider.get_profile.assert_not_called()
    assert not SocialAccount.objects.filter(pk=channel.pk).exists()


def test_a_failed_proving_refresh_does_not_extend_verification(channel):
    now = _verified(channel, profile_days_ago=3)
    checked = channel.youtube_authorization_checked_at
    provider = provider_for(channel)
    provider.refresh_token.side_effect = APIError("network", status_code=503)
    check_connection(channel, provider=provider, now=now)
    channel.refresh_from_db()
    assert channel.youtube_authorization_checked_at == checked


def test_six_hourly_round_skips_youtube_channels_verified_today(channel, organization):
    from apps.social_accounts.tasks import schedule_all_health_checks

    other = SocialAccount.objects.create(
        workspace=channel.workspace,
        platform="youtube",
        account_platform_id="UCStale",
        account_name="Stale",
        oauth_access_token="fictional-access",
        oauth_refresh_token="fictional-refresh",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        youtube_authorization_checked_at=timezone.now() - timedelta(hours=30),
    )
    SocialAccount.objects.filter(pk=channel.pk).update(
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        youtube_authorization_checked_at=timezone.now() - timedelta(hours=2),
    )
    with patch("apps.social_accounts.tasks.check_social_account_health") as queued:
        schedule_all_health_checks.now()
    assert [call.args[0] for call in queued.call_args_list] == [str(other.pk)]


def test_a_video_analytics_no_longer_finds_is_checked_by_the_next_compliance_run(channel):
    from apps.analytics.tasks import _sync_account_posts

    now = timezone.now()
    gone = video(channel, age=2)
    PlatformPost.objects.filter(pk=gone.pk).update(youtube_video_checked_at=now - timedelta(hours=1))
    gone.refresh_from_db()
    provider = provider_for(channel)
    with patch("apps.analytics.tasks._post_batch_size", return_value=50):
        _sync_account_posts(channel, provider, "fictional-access", [gone], now.date())
    gone.refresh_from_db()
    assert gone.youtube_video_checked_at is None
    check_connection(channel, provider=provider_for(channel), now=now)
    assert not PlatformPost.objects.filter(pk=gone.pk).exists()


def test_a_channel_marked_unavailable_is_read_before_it_is_connected_again(channel):
    from apps.social_accounts.error_messages import CHANNEL_UNAVAILABLE_MESSAGE

    now = _verified(channel, profile_days_ago=1)
    SocialAccount.objects.filter(pk=channel.pk).update(
        connection_status=SocialAccount.ConnectionStatus.ERROR, last_error=CHANNEL_UNAVAILABLE_MESSAGE
    )
    channel.refresh_from_db()
    provider = provider_for(channel)
    provider.get_profile.return_value = AccountProfile(platform_id="", name="Unknown")
    check_connection(channel, provider=provider, now=now)
    provider.get_profile.assert_called_once()
    channel.refresh_from_db()
    assert channel.connection_status == SocialAccount.ConnectionStatus.ERROR


def test_analytics_read_of_a_video_counts_as_its_confirmation(channel):
    from apps.analytics.tasks import _sync_account_posts

    old = video(channel, age=2)
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {"old-video": PostMetrics()}
    with patch("apps.analytics.tasks._post_batch_size", return_value=50):
        _sync_account_posts(channel, provider, "fictional-access", [old], timezone.now().date())
    old.refresh_from_db()
    assert old.youtube_video_checked_at is not None


def test_deleted_video_removes_copies_but_preserves_original_post_and_upload(channel):
    old = video(channel)
    authored = old.post
    asset = MediaAsset.objects.create(
        workspace=channel.workspace, filename="original.mp4", file="original.mp4", media_type="video"
    )
    message = comment(channel, refreshed=timezone.now())
    check_connection(channel, provider=provider_for(channel))
    assert not PlatformPost.objects.filter(pk=old.pk).exists()
    assert not InboxMessage.objects.filter(pk=message.pk).exists()
    assert Post.objects.filter(pk=authored.pk).exists()
    assert MediaAsset.objects.filter(pk=asset.pk).exists()


@pytest.mark.parametrize(
    "error", [QuotaExceededError("quota", quota_scope="data"), APIError("network", status_code=503)]
)
def test_retryable_errors_do_not_revoke_grants_or_extend_verification(channel, error):
    checked = timezone.now() - timedelta(days=28)
    channel.youtube_authorization_checked_at = checked
    channel.save(update_fields=["youtube_authorization_checked_at"])
    provider = provider_for(channel)
    provider.get_profile.side_effect = error
    check_connection(channel, provider=provider)
    channel.refresh_from_db()
    assert channel.youtube_authorization_checked_at == checked


def test_failed_verification_cannot_extend_retention_forever(channel):
    channel.youtube_authorization_checked_at = timezone.now() - timedelta(days=29)
    channel.save(update_fields=["youtube_authorization_checked_at"])
    provider = provider_for(channel)
    provider.get_profile.side_effect = APIError("network", status_code=503)
    check_connection(channel, provider=provider)
    assert not SocialAccount.objects.filter(pk=channel.pk).exists()


def test_confirmed_invalid_grant_purges_immediately(channel):
    channel.token_expires_at = timezone.now() - timedelta(hours=2)
    channel.save(update_fields=["token_expires_at"])
    provider = provider_for(channel)
    provider.refresh_token.side_effect = OAuthError("invalid grant", raw_response={"error": "invalid_grant"})
    check_connection(channel, provider=provider)
    assert not SocialAccount.objects.filter(pk=channel.pk).exists()


def test_missing_scope_is_retryable_and_does_not_force_existing_reconnection(channel):
    provider = provider_for(channel)
    provider.get_profile.side_effect = APIError(
        "Insufficient scope",
        status_code=403,
        raw_response={"error": {"errors": [{"reason": "insufficientPermissions"}]}},
    )
    check_connection(channel, provider=provider)
    channel.refresh_from_db()
    assert not channel.analytics_needs_reconnect
    assert channel.oauth_refresh_token == "fictional-refresh"


def test_a_grant_that_no_longer_reaches_the_channel_stops_the_inbox(channel):
    """The inbox polls the stored channel id; this check is what ties it to the grant."""
    from apps.social_accounts.error_messages import CHANNEL_UNAVAILABLE_MESSAGE

    channel.connection_status = SocialAccount.ConnectionStatus.CONNECTED
    channel.save(update_fields=["connection_status"])
    provider = provider_for(channel)
    # What ``get_profile`` answers when the grant lists no matching channel.
    provider.get_profile.return_value = AccountProfile(platform_id="", name="Unknown")

    check_connection(channel, provider=provider, enforce=False)

    channel.refresh_from_db()
    assert channel.connection_status == SocialAccount.ConnectionStatus.ERROR
    assert channel.last_error == CHANNEL_UNAVAILABLE_MESSAGE
    assert channel.account_name == "Channel"
    inbox_provider = Mock()
    with patch("apps.inbox.tasks.get_provider", return_value=inbox_provider):
        InboxSyncEngine().sync_all()
    inbox_provider.get_messages.assert_not_called()


@pytest.mark.parametrize("utc_hour", [3, 12], ids=["pacific-day-behind-utc", "same-day"])
def test_history_keeps_180_days_and_drops_arbitrary_old_response_payloads(channel, utc_hour):
    # Pinned rather than read off the wall clock: before 07:00/08:00 UTC the
    # Pacific date is still yesterday, and that is the window a UTC-dated test
    # only failed in when CI happened to run then.
    now = timezone.now().replace(hour=utc_hour, minute=0, second=0, microsecond=0)
    today = now.astimezone(PACIFIC).date()
    old = AccountInsightsSnapshot.objects.create(
        social_account=channel, metric_key="views", date=today - timedelta(days=181), value=4
    )
    retained = AccountInsightsSnapshot.objects.create(
        social_account=channel,
        metric_key="views",
        date=today - timedelta(days=179),
        value=3,
        raw={"source": "youtube_analytics", "copied_profile": "Old"},
    )
    AccountInsightsSnapshot.objects.filter(pk=retained.pk).update(captured_at=now - timedelta(days=30))
    check_connection(channel, provider=provider_for(channel), now=now)
    assert not AccountInsightsSnapshot.objects.filter(pk=old.pk).exists()
    retained.refresh_from_db()
    assert retained.raw == {"source": "youtube_analytics"}
    assert retained.value == 3


def test_local_purge_is_idempotent_and_revocation_outbox_is_encrypted(channel, user):
    from background_task.models import Task

    old = video(channel)
    message = comment(channel)
    Notification.objects.create(
        user=user, event_type="new_inbox_message", title="Copy", data={"message_id": str(message.pk)}
    )
    Notification.objects.create(
        user=user, event_type="post_failed", title="API error copy", data={"platform_post_id": str(old.pk)}
    )
    AccountInsightsSnapshot.objects.create(
        social_account=channel, metric_key="views", date=timezone.now().date(), value=4
    )
    YouTubePeriodReport.objects.create(
        social_account=channel, start_date=timezone.now().date(), end_date=timezone.now().date(), metrics={"views": 4}
    )
    Task.objects.create(task_name="test", task_params='[["' + str(channel.pk) + '"], {}]', run_at=timezone.now())
    purge_connection(channel)
    purge_connection(channel)
    assert not SocialAccount.objects.filter(pk=channel.pk).exists()
    assert not AccountInsightsSnapshot.objects.exists()
    assert not YouTubePeriodReport.objects.exists()
    assert not Notification.objects.filter(data__message_id=str(message.pk)).exists()
    assert not Notification.objects.filter(data__platform_post_id=str(old.pk)).exists()
    assert not Task.objects.filter(task_name="test").exists()
    assert Post.objects.filter(pk=old.post_id).exists()
    retry = YouTubeRevocation.objects.get()
    with connection.cursor() as cursor:
        cursor.execute("SELECT token FROM social_accounts_youtuberevocation WHERE id = %s", [retry.pk])
        assert "fictional-refresh" not in cursor.fetchone()[0]
    with patch("providers.get_provider") as get_provider:
        get_provider.return_value.revoke_token.return_value = False
        attempt_revocation(retry.pk)
    retry.refresh_from_db()
    assert retry.attempts == 1
    retry.expires_at = timezone.now() - timedelta(seconds=1)
    retry.save(update_fields=["expires_at"])
    retry_youtube_revocations.now()
    assert not YouTubeRevocation.objects.exists()


def test_deleted_authorizer_purges_known_connection_but_does_not_guess_legacy_owner(channel, user):
    legacy = SocialAccount.objects.create(
        workspace=channel.workspace, platform="youtube", account_platform_id="UCLegacy"
    )
    channel.youtube_authorized_by = user
    channel.save(update_fields=["youtube_authorized_by"])
    user.delete()
    assert not SocialAccount.objects.filter(pk=channel.pk).exists()
    assert SocialAccount.objects.filter(pk=legacy.pk).exists()


def test_new_and_voluntary_reconnections_record_actual_authorizer(channel, user):
    profile = AccountProfile(platform_id=channel.account_platform_id, name="Renewed")
    with patch("apps.social_accounts.views.subscribe_account_webhooks_task"):
        connected = _create_or_update_account(
            workspace_id=channel.workspace_id,
            platform="youtube",
            profile=profile,
            access_token="renewed",
            authorizing_user=user,
        )
    assert connected.youtube_authorized_by_id == user.pk
    assert connected.youtube_data_generation > channel.youtube_data_generation


def test_pending_inbox_and_snapshot_writers_cannot_recreate_purged_data(channel):
    old = video(channel)
    request_generation = channel.youtube_data_generation
    purge_connection(channel)
    assert _write_post_snapshot(old, {"views": 100}, timezone.now().date(), youtube_generation=request_generation) == 0
    message = ProviderMessage(
        platform_message_id="pending",
        sender_id="sender",
        sender_name="Sender",
        text="Pending copy",
        timestamp=timezone.now(),
        message_type="comment",
        extra={},
    )
    InboxSyncEngine()._upsert_message(channel, message)
    assert not InboxMessage.objects.exists()


def test_org_request_purges_youtube_immediately_and_preserves_other_platforms(channel, user):
    org = channel.workspace.organization
    OrgMembership.objects.filter(user=user).delete()
    OrgMembership.objects.create(user=user, organization=org, org_role="owner")
    WorkspaceMembership.objects.create(user=user, workspace=channel.workspace, workspace_role="owner")
    user.last_workspace_id = channel.workspace_id
    user.save(update_fields=["last_workspace_id"])
    other = SocialAccount.objects.create(
        workspace=channel.workspace, platform="instagram_login", account_platform_id="IGKeep"
    )
    old = video(channel)
    other_post = PlatformPost.objects.create(post=old.post, social_account=other)
    client = Client()
    client.force_login(user)
    result = client.post(reverse("organizations:settings"), {"action": "delete_organization"})
    assert result.status_code == 302
    assert not SocialAccount.objects.filter(pk=channel.pk).exists()
    assert PlatformPost.objects.filter(pk=other_post.pk).exists()
    org.refresh_from_db()
    assert org.is_deletion_pending
    assert org.deletion_scheduled_for > timezone.now() + timedelta(days=13)
    page = client.get(reverse("organizations:settings"))
    assert "reconnecting YouTube" in page.content.decode()


def test_daily_task_covers_every_status_and_dry_run_is_read_only(channel, settings):
    settings.YOUTUBE_COMPLIANCE_ENFORCEMENT = True
    for status in SocialAccount.ConnectionStatus.values:
        SocialAccount.objects.create(
            workspace=channel.workspace, platform="youtube", account_platform_id=status, connection_status=status
        )
    with patch("apps.social_accounts.youtube_compliance.check_connection") as check:
        enforce_youtube_retention.now()
        assert check.call_count == 5
    output = StringIO()
    call_command("youtube_compliance_report", stdout=output)
    assert '"dry_run": true' in output.getvalue()
    assert SocialAccount.objects.filter(platform="youtube").count() == 5


def test_stale_grant_rejection_cannot_purge_a_voluntarily_renewed_connection(channel):
    provider = provider_for(channel)

    def rejected(*args, **kwargs):
        SocialAccount.objects.filter(pk=channel.pk).update(youtube_data_generation=1, oauth_access_token="renewed")
        raise OAuthError("old grant", raw_response={"error": "invalid_grant"})

    # Profile requests run outside the refresh lock, so a reconnect can finish
    # while the platform's rejection of the previous grant is still in flight.
    provider.get_profile.side_effect = rejected
    check_connection(channel, provider=provider)
    current = SocialAccount.objects.get(pk=channel.pk)
    assert current.oauth_access_token == "renewed"


def test_stale_token_refresh_cannot_overwrite_a_new_grant(channel):
    from providers.exceptions import TokenExpiredError

    provider = provider_for(channel)
    # A reconnect completes before the stale caller acquires the refresh lock.
    # A reconnect during the request waits for that lock (see test_oauth_refresh).
    SocialAccount.objects.filter(pk=channel.pk).update(youtube_data_generation=1, oauth_access_token="renewed")
    with pytest.raises(TokenExpiredError):
        channel.refresh_oauth_token(provider)
    provider.refresh_token.assert_not_called()
    channel.refresh_from_db()
    assert channel.oauth_access_token == "renewed"


@pytest.mark.parametrize("refresh", [False, True])
def test_youtube_health_metadata_preserves_a_later_publisher_refresh(channel, refresh):
    channel.token_expires_at = timezone.now() + timedelta(days=-1 if refresh else 30)
    channel.save(update_fields=["token_expires_at"])
    provider = provider_for(channel)
    profile = provider.get_profile.return_value
    provider.refresh_token.return_value = OAuthTokens(
        access_token="health-access", refresh_token="health-refresh", expires_in=3600
    )
    publisher = Mock()
    publisher.refresh_token.return_value = OAuthTokens(
        access_token="publisher-access", refresh_token="publisher-refresh", expires_in=7200
    )

    def get_profile(*args, **kwargs):
        current = SocialAccount.objects.get(pk=channel.pk)
        current.refresh_oauth_token(publisher, enqueue_backfill=False)
        return profile

    provider.get_profile.side_effect = get_profile
    check_connection(channel, provider=provider)
    channel.refresh_from_db()
    assert channel.oauth_access_token == "publisher-access"
    assert channel.oauth_refresh_token == "publisher-refresh"
    assert channel.token_expires_at > timezone.now() + timedelta(minutes=119)
    publisher.refresh_token.assert_called_once_with("health-refresh" if refresh else "fictional-refresh")


def test_deletion_pending_organization_cannot_recreate_youtube_connections(channel, user):
    from django.core.exceptions import PermissionDenied

    org = channel.workspace.organization
    org.deletion_requested_at = timezone.now()
    org.save(update_fields=["deletion_requested_at"])
    with pytest.raises(PermissionDenied):
        _create_or_update_account(
            workspace_id=channel.workspace_id,
            platform="youtube",
            profile=AccountProfile(platform_id="new-channel", name="New"),
            access_token="new",
            authorizing_user=user,
        )
    assert not SocialAccount.objects.filter(account_platform_id="new-channel").exists()


def test_staging_gate_prevents_automatic_retention_cleanup(channel):
    old = video(channel)
    message = comment(channel, refreshed=timezone.now() - timedelta(days=29))
    check_connection(channel, provider=provider_for(channel), enforce=False)
    assert PlatformPost.objects.filter(pk=old.pk).exists()
    assert InboxMessage.objects.filter(pk=message.pk).exists()


def test_latest_lifetime_statistic_survives_history_expiry_only_for_verified_video(channel):
    old = video(channel, age=400)
    now = timezone.now()
    current = PostInsightsSnapshot.objects.create(
        platform_post=old, metric_key="watch_time", date=now.date() - timedelta(days=190), value=240
    )
    previous = PostInsightsSnapshot.objects.create(
        platform_post=old, metric_key="watch_time", date=now.date() - timedelta(days=191), value=230
    )
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {"old-video": PostMetrics(extra={"reported_metrics": {"views": 2}})}
    check_connection(channel, provider=provider, now=now)
    assert PostInsightsSnapshot.objects.filter(pk=current.pk).exists()
    assert not PostInsightsSnapshot.objects.filter(pk=previous.pk).exists()
    # Due again (VIDEO_RECHECK_DAYS), and now gone from YouTube.
    PlatformPost.objects.filter(pk=old.pk).update(youtube_video_checked_at=now - timedelta(days=21))
    provider.get_post_metrics_batch.return_value = {}
    check_connection(channel, provider=provider, now=now)
    assert not PostInsightsSnapshot.objects.filter(pk=current.pk).exists()


def test_legacy_copy_ages_use_successful_retrieval_not_publication_or_migration(channel):
    now = timezone.now()
    message = comment(channel)
    InboxMessage.objects.filter(pk=message.pk).update(created_at=now - timedelta(days=29), received_at=now)
    SocialAccount.objects.filter(pk=channel.pk).update(connected_at=now - timedelta(days=29))
    provider = provider_for(channel)
    provider.get_profile.side_effect = APIError("network", status_code=503)
    check_connection(channel, provider=provider, now=now)
    assert not InboxMessage.objects.filter(pk=message.pk).exists()
    channel.refresh_from_db()
    assert channel.account_name == ""
    assert channel.oauth_refresh_token == "fictional-refresh"


def test_recent_legacy_statistics_retrieval_survives_old_migration_clock(channel):
    now = timezone.now()
    old = video(channel, age=400)
    SocialAccount.objects.filter(pk=channel.pk).update(
        youtube_authorization_checked_at=now,
        youtube_verification_started_at=now - timedelta(days=30),
    )
    PostInsightsSnapshot.objects.create(platform_post=old, metric_key="views", date=now.date(), value=2)
    provider = provider_for(channel)
    provider.get_profile.side_effect = APIError("network", status_code=503)
    check_connection(channel, provider=provider, now=now)
    assert PlatformPost.objects.filter(pk=old.pk).exists()


def test_upload_response_copies_and_old_logs_are_removed_without_losing_authored_settings(channel, user):
    from apps.publisher.models import PublishLog

    now = timezone.now()
    old = video(channel)
    old.platform_extra = {"privacy_status": "private", "tags": ["authored"], "snippet": {"title": "API copy"}}
    old.save(update_fields=["platform_extra"])
    log = PublishLog.objects.create(platform_post=old, response_body="API copy")
    PublishLog.objects.filter(pk=log.pk).update(created_at=now - timedelta(days=29))
    notice = Notification.objects.create(
        user=user, event_type="post_failed", title="API error", data={"platform_post_id": str(old.pk)}
    )
    Notification.objects.filter(pk=notice.pk).update(created_at=now - timedelta(days=29))
    provider = provider_for(channel)
    provider.get_post_metrics_batch.return_value = {"old-video": PostMetrics()}
    check_connection(channel, provider=provider, now=now)
    old.refresh_from_db()
    assert old.platform_extra == {"privacy_status": "private", "tags": ["authored"]}
    assert not PublishLog.objects.filter(pk=log.pk).exists()
    assert not Notification.objects.filter(pk=notice.pk).exists()


def test_project_inventory_records_resolution_without_disclosing_credentials(channel, settings):
    from apps.credentials.models import PlatformCredential

    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        "youtube": {"client_id": "594155589966-fictional.apps.googleusercontent.com", "client_secret": "env-secret"}
    }
    settings.GOOGLE_AUTH_CLIENT_ID = "123456-login.apps.googleusercontent.com"
    PlatformCredential.objects.create(
        organization=channel.workspace.organization,
        platform="youtube",
        credentials={"client_id": "987654-override.apps.googleusercontent.com", "client_secret": "org-secret"},
    )
    output = StringIO()
    call_command("youtube_project_inventory", environment="fixture staging", stdout=output)
    serialized = output.getvalue()
    assert "env-secret" not in serialized and "org-secret" not in serialized
    assert "fictional.apps.googleusercontent.com" not in serialized
    inventory = json.loads(serialized)
    assert inventory["runtime"][0]["candidate_project_number"] == "594155589966"
    assert inventory["runtime"][0]["project_number"] is None
    resolved = next(row for row in inventory["runtime"] if "organization_id" in row)
    assert resolved["organization_override_present"] is True
    assert resolved["organization_override_active"] is False
    assert resolved["credential_fingerprint"] == inventory["runtime"][0]["credential_fingerprint"]
    assert inventory["organization_overrides"][0]["candidate_project_number"] == "987654"
    assert inventory["organization_overrides"][0]["active"] is False


def test_clones_versions_and_purge_preserve_authored_content_without_api_payload_copies(channel, user):
    from apps.composer.models import PostVersion
    from apps.composer.services import clone_post
    from apps.composer.views import _save_version

    old = video(channel)
    old.platform_extra = {"privacy_status": "private", "tags": ["authored"], "snippet": {"title": "API copy"}}
    old.save(update_fields=["platform_extra"])
    other = SocialAccount.objects.create(
        workspace=channel.workspace, platform="instagram_login", account_platform_id="history-other"
    )
    historic = PostVersion.objects.create(
        post=old.post,
        version_number=1,
        snapshot={
            "caption": "Authored caption",
            "platform_posts": [
                {"social_account_id": str(channel.pk), "platform_extra": old.platform_extra},
                {"social_account_id": str(other.pk), "platform_extra": {"snippet": "Other platform content"}},
            ],
        },
    )
    cloned = clone_post(old.post)
    assert cloned.platform_posts.get().platform_extra == {"privacy_status": "private", "tags": ["authored"]}
    _save_version(old.post, user)
    assert old.post.versions.get(version_number=2).snapshot["platform_posts"][0]["platform_extra"] == {
        "privacy_status": "private",
        "tags": ["authored"],
    }
    purge_connection(channel)
    historic.refresh_from_db()
    assert historic.snapshot["caption"] == "Authored caption"
    assert historic.snapshot["platform_posts"][0]["platform_extra"] == {
        "privacy_status": "private",
        "tags": ["authored"],
    }
    assert historic.snapshot["platform_posts"][1]["platform_extra"] == {"snippet": "Other platform content"}
    assert Post.objects.filter(pk=cloned.pk).exists()
