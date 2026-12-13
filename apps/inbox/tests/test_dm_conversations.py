"""DM conversation grouping for the inbox feed (no DB required)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from apps.inbox.conversations import collapse_dm_feed, dm_conversation_key


def _dm(*, handle, body, minutes_ago, account_id="acc-1", mid=None):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        message_type="dm",
        social_account_id=account_id,
        sender_handle=handle,
        body=body,
        received_at=now - timedelta(minutes=minutes_ago),
        created_at=now - timedelta(minutes=minutes_ago),
        platform_message_id=mid or str(uuid4()),
        status="open",
        extra={"sender": {"id": handle}, "sender_id": handle},
    )


def test_collapse_dm_feed_groups_same_sender():
    newer = _dm(handle="psid-1", body="i need a service", minutes_ago=0, mid="m-2")
    other = _dm(handle="psid-2", body="hello", minutes_ago=1, mid="m-3")
    older = _dm(handle="psid-1", body="ahlan", minutes_ago=2, mid="m-1")
    comment = SimpleNamespace(
        message_type="comment",
        social_account_id="acc-1",
        sender_handle="psid-1",
        body="nice post",
        received_at=newer.received_at - timedelta(seconds=30),
        created_at=newer.received_at - timedelta(seconds=30),
        platform_message_id="c-1",
        status="open",
        extra={},
    )

    rows = collapse_dm_feed([newer, other, older, comment], limit=50)
    assert [r.platform_message_id for r in rows] == ["m-2", "m-3", "c-1"]
    assert rows[0].dm_thread_count == 2
    assert rows[1].dm_thread_count == 1
    assert rows[2].dm_thread_count == 1
    assert dm_conversation_key(newer) == dm_conversation_key(older)
    assert dm_conversation_key(comment) is None
