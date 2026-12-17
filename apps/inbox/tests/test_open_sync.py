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
