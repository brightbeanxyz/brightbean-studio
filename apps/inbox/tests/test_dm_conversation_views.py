"""DM conversations in the inbox feed, detail panel and bulk actions."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.inbox.conversations import (
    annotate_dm_conversations,
    build_dm_conversation_thread,
    collapse_dm_conversations,
    dm_item_starts_group,
    group_dm_thread,
)
from apps.inbox.models import InboxMessage, InboxReply, InternalNote
from apps.inbox.tasks import InboxSyncEngine
from apps.inbox.webhooks import _handle_facebook_messaging
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount

DM = InboxMessage.MessageType.DM
UNREAD = InboxMessage.Status.UNREAD


@pytest.fixture
def logged_in(client, inbox_workspace, org_owner, user):
    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    client.force_login(user)
    return client


def _dm(account, peer, mid, *, minutes_ago, body=None, status=UNREAD, extra=None):
    return InboxMessage(
        workspace=account.workspace,
        social_account=account,
        platform_message_id=mid,
        message_type=DM,
        sender_name=f"Customer {peer}",
        sender_handle=peer,
        body=body if body is not None else f"body {mid}",
        status=status,
        extra=extra if extra is not None else {"sender_id": peer, "conversation_id": f"c-{peer}"},
        received_at=timezone.now() - timedelta(minutes=minutes_ago),
    )


def _feed(client, workspace, query=""):
    return client.get(f"/workspace/{workspace.id}/inbox/{query}").content.decode()


@pytest.mark.django_db
def test_feed_collapses_a_peer_into_one_row_with_the_full_count(logged_in, inbox_workspace, inbox_account):
    InboxMessage.objects.bulk_create(
        [_dm(inbox_account, "psid-1", f"a-{i}", minutes_ago=i) for i in range(3)]
        + [_dm(inbox_account, "psid-2", "b-0", minutes_ago=1)]
    )
    # A comment by the same person is not part of the DM conversation.
    comment = _dm(inbox_account, "psid-1", "c-0", minutes_ago=2)
    comment.message_type = InboxMessage.MessageType.COMMENT
    comment.save()

    html = _feed(logged_in, inbox_workspace)

    assert "body a-0" in html
    assert "body a-1" not in html and "body a-2" not in html
    assert "body b-0" in html
    assert "body c-0" in html
    assert html.count("3 msgs") == 1
    assert "1 msgs" not in html


@pytest.mark.django_db
def test_a_chatty_peer_does_not_push_everyone_else_off_the_feed(logged_in, inbox_workspace, inbox_account):
    """The first page used to be cut from the newest 200 rows before grouping."""
    InboxMessage.objects.bulk_create(
        [_dm(inbox_account, "psid-chatty", f"chat-{i}", minutes_ago=i) for i in range(210)]
        + [_dm(inbox_account, "psid-quiet", "quiet-0", minutes_ago=500)]
    )

    html = _feed(logged_in, inbox_workspace)

    assert "body chat-0" in html
    assert "body quiet-0" in html
    assert "210 msgs" in html


@pytest.mark.django_db
def test_same_peer_on_two_accounts_stays_two_conversations(logged_in, inbox_workspace, inbox_account):
    other = SocialAccount.objects.create(
        workspace=inbox_workspace,
        platform="instagram",
        account_platform_id="ig-1",
        account_name="IG",
        oauth_access_token="tok",
    )
    InboxMessage.objects.bulk_create(
        [_dm(inbox_account, "same", "fb-0", minutes_ago=0), _dm(other, "same", "ig-0", minutes_ago=1)]
    )

    html = _feed(logged_in, inbox_workspace)

    assert "body fb-0" in html
    assert "body ig-0" in html


@pytest.mark.django_db
def test_filters_pick_the_newest_matching_message_of_a_conversation(logged_in, inbox_workspace, inbox_account):
    InboxMessage.objects.bulk_create(
        [
            _dm(inbox_account, "psid-1", "new", minutes_ago=0, status=InboxMessage.Status.OPEN),
            _dm(inbox_account, "psid-1", "old", minutes_ago=5, status=UNREAD),
        ]
    )

    html = _feed(logged_in, inbox_workspace, "?status=unread")

    assert "body old" in html
    assert "body new" not in html


@pytest.mark.django_db
def test_conversation_panel_shows_each_messages_attachments(logged_in, inbox_workspace, inbox_account):
    older = _dm(
        inbox_account,
        "psid-1",
        "img",
        minutes_ago=5,
        body="",
        extra={
            "sender_id": "psid-1",
            "attachments": [{"type": "image", "payload": {"url": "https://cdn.example/a.jpg"}}],
        },
    )
    newer = _dm(inbox_account, "psid-1", "txt", minutes_ago=0)
    InboxMessage.objects.bulk_create([older, newer])

    html = logged_in.get(f"/workspace/{inbox_workspace.id}/inbox/{newer.id}/", HTTP_HX_REQUEST="true").content.decode()

    assert "https://cdn.example/a.jpg" in html
    assert "body txt" in html


@pytest.mark.django_db
def test_opening_any_message_shows_the_whole_conversation_and_replies(logged_in, inbox_workspace, inbox_account, user):
    older = _dm(inbox_account, "psid-1", "first", minutes_ago=10)
    newer = _dm(inbox_account, "psid-1", "second", minutes_ago=0)
    stranger = _dm(inbox_account, "psid-2", "stranger", minutes_ago=3)
    InboxMessage.objects.bulk_create([older, newer, stranger])
    InboxReply.objects.create(
        inbox_message=older, author=user, body="our answer", status=InboxReply.Status.SENT, sent_at=timezone.now()
    )

    html = logged_in.get(f"/workspace/{inbox_workspace.id}/inbox/{older.id}/", HTTP_HX_REQUEST="true").content.decode()

    assert "body first" in html and "body second" in html and "our answer" in html
    assert "body stranger" not in html
    # Replies go to the newest message, whichever one was opened.
    assert f"/inbox/{newer.id}/reply/" in html
    assert set(InboxMessage.objects.filter(sender_handle="psid-1").values_list("status", flat=True)) == {"open"}
    assert InboxMessage.objects.get(pk=stranger.pk).status == UNREAD


@pytest.mark.django_db
def test_bulk_resolve_resolves_the_whole_conversation(logged_in, inbox_workspace, inbox_account):
    newest = _dm(inbox_account, "psid-1", "n", minutes_ago=0)
    InboxMessage.objects.bulk_create(
        [newest, _dm(inbox_account, "psid-1", "o", minutes_ago=5), _dm(inbox_account, "psid-2", "x", minutes_ago=1)]
    )

    response = logged_in.post(
        f"/workspace/{inbox_workspace.id}/inbox/bulk-action/",
        {"message_ids": str(newest.id), "action": "resolve"},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    statuses = dict(InboxMessage.objects.values_list("platform_message_id", "status"))
    assert statuses == {"n": "resolved", "o": "resolved", "x": "unread"}
    html = response.content.decode()
    assert "body n" in html and "body o" not in html


@pytest.mark.django_db
def test_grouped_row_shows_how_many_messages_are_new(logged_in, inbox_workspace, inbox_account):
    InboxMessage.objects.bulk_create(
        [
            _dm(inbox_account, "psid-1", "a-0", minutes_ago=0, status=UNREAD),
            _dm(inbox_account, "psid-1", "a-1", minutes_ago=1, status=UNREAD),
            _dm(inbox_account, "psid-1", "a-2", minutes_ago=2, status=InboxMessage.Status.OPEN),
            _dm(inbox_account, "psid-2", "b-0", minutes_ago=3, status=InboxMessage.Status.OPEN),
            _dm(inbox_account, "psid-2", "b-1", minutes_ago=4, status=InboxMessage.Status.OPEN),
        ]
    )

    html = _feed(logged_in, inbox_workspace)

    assert "3 msgs<span data-dm-new> · 2 new</span>" in html
    # Nothing new in a fully read conversation: no "0 new".
    assert "2 msgs</span>" in html
    assert "0 new" not in html


@pytest.mark.django_db
def test_unread_counts_come_from_one_query_for_the_whole_page(
    inbox_workspace, inbox_account, django_assert_num_queries
):
    rows = [
        _dm(inbox_account, f"psid-{peer}", f"{peer}-{i}", minutes_ago=peer * 10 + i, status=UNREAD if i else "open")
        for peer in range(5)
        for i in range(3)
    ]
    InboxMessage.objects.bulk_create(rows)
    # As the feed queries it: the peer key needs the account's own ids.
    feed_qs = InboxMessage.objects.for_workspace(inbox_workspace.id).select_related("social_account")
    page = list(collapse_dm_conversations(feed_qs))
    assert len(page) == 5

    with django_assert_num_queries(1):
        annotated = annotate_dm_conversations(page, inbox_workspace)

    assert {(m.dm_thread_count, m.dm_unread_count) for m in annotated} == {(3, 2)}


@pytest.mark.django_db
def test_dm_thread_groups_by_sender_and_pause(user):
    start = timezone.now()
    customer = [InboxMessage(pk=i) for i in range(4)]
    ours = InboxReply(author=user)
    note = InternalNote(author=user)
    thread = [
        ("inbound", customer[0], start),
        ("inbound", customer[1], start + timedelta(minutes=2)),
        ("reply", ours, start + timedelta(minutes=3)),
        ("note", note, start + timedelta(minutes=4)),
        ("inbound", customer[2], start + timedelta(minutes=5)),
        # Same sender, but after a long pause: a new group with its own time.
        ("inbound", customer[3], start + timedelta(minutes=30)),
    ]

    assert [starts for *_, starts in group_dm_thread(thread)] == [True, False, True, True, True, True]


@pytest.mark.django_db
def test_conversation_panel_draws_chat_bubbles_with_grouped_timestamps(logged_in, inbox_workspace, inbox_account, user):
    first = _dm(inbox_account, "psid-1", "one", minutes_ago=30)
    second = _dm(inbox_account, "psid-1", "two", minutes_ago=29)
    InboxMessage.objects.bulk_create([first, second])
    InboxReply.objects.create(
        inbox_message=second,
        author=user,
        body="our answer",
        status=InboxReply.Status.SENT,
        sent_at=timezone.now() - timedelta(minutes=28),
    )
    InternalNote.objects.create(inbox_message=second, author=user, body="team only")

    html = logged_in.get(f"/workspace/{inbox_workspace.id}/inbox/{first.id}/", HTTP_HX_REQUEST="true").content.decode()

    # Customer group, our reply, the note: three groups, three timestamps.
    assert html.count("data-chat-time") == 3
    assert 'style="background: var(--primary);"' in html  # our reply in the accent colour
    assert "Internal note ·" in html
    assert html.index("body two") < html.index("our answer") < html.index("team only")


@pytest.mark.django_db
def test_note_added_to_a_dm_is_appended_as_a_bubble(logged_in, inbox_workspace, inbox_account):
    message = _dm(inbox_account, "psid-1", "one", minutes_ago=1)
    message.save()

    html = logged_in.post(
        f"/workspace/{inbox_workspace.id}/inbox/{message.id}/note/", {"body": "check the order"}, HTTP_HX_REQUEST="true"
    ).content.decode()

    assert "Internal note ·" in html and "check the order" in html
    assert "data-chat-time" in html


@pytest.mark.django_db
def test_attachment_hint_starts_hidden(logged_in, inbox_workspace, inbox_account):
    message = _dm(
        inbox_account,
        "psid-1",
        "img",
        minutes_ago=0,
        extra={"sender_id": "psid-1", "attachments": [{"type": "image", "url": "https://cdn.example/a.jpg"}]},
    )
    message.save()

    html = logged_in.get(
        f"/workspace/{inbox_workspace.id}/inbox/{message.id}/", HTTP_HX_REQUEST="true"
    ).content.decode()

    assert "data-attachment-hint hidden" in html


@pytest.mark.django_db
def test_conversation_renders_items_without_an_author(logged_in, inbox_workspace, inbox_account):
    """Authors go null when a teammate is deleted or an API key has no issuer."""
    older = _dm(inbox_account, "psid-1", "first", minutes_ago=10)
    newer = _dm(inbox_account, "psid-1", "second", minutes_ago=0)
    InboxMessage.objects.bulk_create([older, newer])
    InboxReply.objects.create(
        inbox_message=older, author=None, body="orphan reply", status=InboxReply.Status.SENT, sent_at=timezone.now()
    )
    InboxReply.objects.create(inbox_message=older, author=None, body="orphan draft")
    InternalNote.objects.create(inbox_message=older, author=None, body="orphan note")

    response = logged_in.get(f"/workspace/{inbox_workspace.id}/inbox/{newer.id}/", HTTP_HX_REQUEST="true")

    assert response.status_code == 200
    html = response.content.decode()
    assert "orphan reply" in html and "orphan draft" in html and "orphan note" in html
    assert "Internal note · Team" in html


@pytest.mark.django_db
def test_page_authored_legacy_rows_stay_out_of_customer_conversations(logged_in, inbox_workspace, inbox_account):
    """Facebook polling once imported the Page's own messages with its id as the handle."""
    page_id = inbox_account.account_platform_id
    legacy = [
        _dm(inbox_account, page_id, f"page-{i}", minutes_ago=i, extra={"conversation_id": f"c-{i}"}) for i in range(2)
    ]
    blank = _dm(inbox_account, "", "blank", minutes_ago=3, extra={"sender_id": "psid-1"})
    customer = _dm(inbox_account, "psid-1", "cust", minutes_ago=4)
    InboxMessage.objects.bulk_create([*legacy, blank, customer])

    html = _feed(logged_in, inbox_workspace)

    # Every one of them is its own row; nothing is counted into another.
    for mid in ("page-0", "page-1", "blank", "cust"):
        assert f"body {mid}" in html
    assert "msgs" not in html

    panel = logged_in.get(f"/workspace/{inbox_workspace.id}/inbox/{legacy[0].id}/", HTTP_HX_REQUEST="true")
    assert "body page-1" not in panel.content.decode()
    panel = logged_in.get(f"/workspace/{inbox_workspace.id}/inbox/{customer.id}/", HTTP_HX_REQUEST="true")
    assert "body blank" not in panel.content.decode()

    logged_in.post(
        f"/workspace/{inbox_workspace.id}/inbox/bulk-action/",
        {"message_ids": str(legacy[0].id), "action": "resolve"},
        HTTP_HX_REQUEST="true",
    )
    resolved = set(InboxMessage.objects.filter(status="resolved").values_list("platform_message_id", flat=True))
    assert resolved == {"page-0"}


@pytest.mark.django_db
def test_feed_and_panel_pick_the_same_message_on_a_timestamp_tie(logged_in, inbox_workspace, inbox_account):
    at = timezone.now()
    rows = [_dm(inbox_account, "psid-1", f"tie-{i}", minutes_ago=0) for i in range(4)]
    for row in rows:
        row.received_at = at
    InboxMessage.objects.bulk_create(rows)
    newest = max(rows, key=lambda m: m.pk)

    html = _feed(logged_in, inbox_workspace)
    assert f'id="msg-{newest.id}"' in html

    panel = logged_in.get(f"/workspace/{inbox_workspace.id}/inbox/{rows[0].id}/", HTTP_HX_REQUEST="true")
    assert f"/inbox/{newest.id}/reply/" in panel.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["webhook", "poll"])
def test_new_dm_inherits_the_conversations_assignee(inbox_account, user, path):
    assigned = _dm(inbox_account, "psid-1", "old", minutes_ago=5)
    assigned.assigned_to = user
    assigned.save()
    stamp = timezone.now()

    with patch.object(InboxSyncEngine, "_notify_new_message") as notify:
        if path == "webhook":
            _handle_facebook_messaging(
                inbox_account,
                {
                    "sender": {"id": "psid-1"},
                    "timestamp": int(stamp.timestamp() * 1000),
                    "message": {"mid": "new", "text": "again"},
                },
            )
        else:
            poll = SimpleNamespace(
                platform_message_id="new",
                sender_name="Customer",
                sender_id="psid-1",
                text="again",
                message_type="dm",
                timestamp=stamp,
                extra={"sender_id": "psid-1", "attachments": []},
            )
            InboxSyncEngine()._upsert_message(inbox_account, poll)

    new = InboxMessage.objects.get(platform_message_id="new")
    assert new.assigned_to == user
    # The assignee is the one told about it, not the managers.
    assert notify.call_args.args[0].assigned_to == user


@pytest.mark.django_db
@pytest.mark.parametrize("auto_resolve", [True, False])
def test_reply_status_covers_the_conversation_up_to_the_send(inbox_account, auto_resolve):
    from apps.inbox import services
    from apps.inbox.models import InboxSLAConfig

    InboxSLAConfig.objects.create(workspace=inbox_account.workspace, is_active=True, auto_resolve_on_reply=auto_resolve)
    older = _dm(inbox_account, "psid-1", "older", minutes_ago=10)
    newer = _dm(inbox_account, "psid-1", "newer", minutes_ago=5)
    # Arrives after the reply went out: nobody has answered it yet.
    later = _dm(inbox_account, "psid-1", "later", minutes_ago=-5)
    other = _dm(inbox_account, "psid-2", "other", minutes_ago=5)
    InboxMessage.objects.bulk_create([older, newer, later, other])

    # A draft on an older message answers the newer one too.
    reply = services.create_reply_draft(message=older, body="answer")
    with patch("apps.inbox.services._dispatch_to_platform", return_value="x"):
        services.send_reply_now(reply)

    expected = "resolved" if auto_resolve else "open"
    statuses = dict(InboxMessage.objects.values_list("platform_message_id", "status"))
    assert statuses == {"older": expected, "newer": expected, "later": "unread", "other": "unread"}


@pytest.mark.django_db
def test_appended_item_grouping_matches_the_full_thread(inbox_account, user, django_assert_max_num_queries):
    from apps.accounts.models import User

    other = User.objects.create_user(email="other@example.com", password="x")
    start = timezone.now() - timedelta(hours=2)
    first = _dm(inbox_account, "psid-1", "one", minutes_ago=120)
    second = _dm(inbox_account, "psid-1", "two", minutes_ago=60)
    InboxMessage.objects.bulk_create([first, second])

    def reply(message, author, minutes):
        return InboxReply.objects.create(
            inbox_message=message,
            author=author,
            body="r",
            status=InboxReply.Status.SENT,
            sent_at=start + timedelta(minutes=minutes),
        )

    def note(message, author, minutes):
        created = InternalNote.objects.create(inbox_message=message, author=author, body="n")
        InternalNote.objects.filter(pk=created.pk).update(created_at=start + timedelta(minutes=minutes))
        created.refresh_from_db()
        return created

    reply(first, user, 1)
    reply(first, user, 2)  # same sender, no pause
    note(first, user, 3)  # a note is its own sender
    reply(first, other, 4)  # another teammate
    reply(second, user, 70)  # after the customer wrote again
    note(second, user, 120)  # after a long pause
    InboxReply.objects.create(inbox_message=second, author=user, body="draft")  # not in the thread

    thread, _, _ = build_dm_conversation_thread(second)
    expected = [(kind, item, starts) for kind, item, _, starts in group_dm_thread(thread) if kind != "inbound"]
    assert len(expected) == 6
    for kind, item, starts in expected:
        with django_assert_max_num_queries(4):
            assert dm_item_starts_group(second, kind, item) == starts, (kind, item.created_at)
