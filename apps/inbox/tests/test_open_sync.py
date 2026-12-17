"""Opening the inbox in the web app records the visit and catches up quiet channels."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.members.models import WorkspaceMembership
from apps.workspaces.models import Workspace


@pytest.fixture
def logged_in(client, inbox_workspace, org_owner, user):
    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    client.force_login(user)
    return client


@pytest.mark.django_db
def test_opening_the_inbox_stamps_the_workspace_and_asks_for_a_sync(logged_in, inbox_workspace):
    url = reverse("inbox:feed", kwargs={"workspace_id": inbox_workspace.id})
    with patch("apps.inbox.tasks.request_inbox_sync") as sync:
        assert logged_in.get(url).status_code == 200
    sync.assert_called_once_with(inbox_workspace.id)
    inbox_workspace.refresh_from_db()
    assert inbox_workspace.last_used_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_a_filter_reload_inside_the_inbox_asks_for_nothing(logged_in, inbox_workspace):
    url = reverse("inbox:feed", kwargs={"workspace_id": inbox_workspace.id})
    with patch("apps.inbox.tasks.request_inbox_sync") as sync:
        logged_in.get(url + "?view=mine", HTTP_HX_REQUEST="true")
    sync.assert_not_called()


@pytest.mark.django_db
def test_a_recent_stamp_is_not_rewritten_on_every_request(logged_in, inbox_workspace):
    recent = timezone.now() - timedelta(minutes=5)
    Workspace.objects.filter(pk=inbox_workspace.pk).update(last_used_at=recent)
    url = reverse("inbox:feed", kwargs={"workspace_id": inbox_workspace.id})
    with patch("apps.inbox.tasks.request_inbox_sync"):
        logged_in.get(url)
    inbox_workspace.refresh_from_db()
    assert inbox_workspace.last_used_at == recent


@pytest.mark.django_db
def test_an_inbox_opened_with_a_sync_queued_watches_for_it(logged_in, inbox_workspace):
    url = reverse("inbox:feed", kwargs={"workspace_id": inbox_workspace.id})
    with patch("apps.inbox.tasks.request_inbox_sync", return_value=True):
        page = logged_in.get(url).content.decode()
    assert reverse("inbox:sync_status", kwargs={"workspace_id": inbox_workspace.id}) in page
    with patch("apps.inbox.tasks.request_inbox_sync", return_value=False):
        page = logged_in.get(url).content.decode()
    assert reverse("inbox:sync_status", kwargs={"workspace_id": inbox_workspace.id}) not in page


@pytest.mark.django_db
def test_the_sync_status_says_when_to_reload_the_list(logged_in, inbox_workspace):
    from background_task.models import Task

    from apps.inbox.tasks import sync_workspace_inbox_now

    url = reverse("inbox:sync_status", kwargs={"workspace_id": inbox_workspace.id})
    since = f"?since={int(timezone.now().timestamp())}"
    sync_workspace_inbox_now(str(inbox_workspace.id))
    assert logged_in.get(url + since, HTTP_HX_REQUEST="true").status_code == 204

    Task.objects.all().delete()
    done = logged_in.get(url + since, HTTP_HX_REQUEST="true")
    assert done.status_code == 286
    assert done["HX-Trigger"] == "inboxSynced"

    stale = f"?since={int(timezone.now().timestamp()) - 600}"
    gave_up = logged_in.get(url + stale, HTTP_HX_REQUEST="true")
    assert gave_up.status_code == 286
    assert "HX-Trigger" not in gave_up
