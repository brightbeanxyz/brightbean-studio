"""Connecting Reddit through Composio: link, callback, subreddit picker, disconnect."""

import re
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse

from apps.social_accounts.models import SocialAccount
from apps.social_accounts.reddit_views import (
    REDDIT_LINK_SESSION_KEY,
    REDDIT_SELECT_SESSION_KEY,
    connection_is_shared,
)
from apps.social_accounts.views import _sign_state
from providers.exceptions import APIError
from providers.reddit import RedditProvider
from providers.types import AccountProfile

TOKEN = "ca_abc123:acme_store"
MODERATED = [
    {
        "id": "t5_aaa111",
        "name": "Acme",
        "handle": "r/Acme",
        "subreddit": "Acme",
        "picture": None,
        "followers_count": 691,
    },
    {
        "id": "t5_bbb222",
        "name": "r/acme_sandbox",
        "handle": "r/acme_sandbox",
        "subreddit": "acme_sandbox",
        "picture": None,
        "followers_count": 2,
    },
]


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


@pytest.fixture(autouse=True)
def composio_key(settings):
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        "reddit": {"composio_api_key": "ak_test", "composio_auth_config_id": "ac_cfg"}
    }


def _errors(response):
    return [str(m) for m in get_messages(response.wsgi_request)]


def _profile(name, **extra):
    return AccountProfile(
        platform_id=f"t5_{name.lower()}",
        name=f"{name} community",
        handle=f"r/{name}",
        follower_count=10,
        extra={"subreddit": name, "is_banned": False, **extra},
    )


def _connect_url(workspace):
    return reverse("social_accounts:connect_reddit", kwargs={"workspace_id": workspace.id})


def _select_url(workspace):
    return reverse("social_accounts:select_subreddit", kwargs={"workspace_id": workspace.id})


# ----------------------------------------------------------------------
# Starting
# ----------------------------------------------------------------------


@pytest.mark.django_db
class TestConnectReddit:
    def test_the_grid_offers_reddit_and_hands_over_to_its_own_flow(self, authenticated_client, workspace):
        grid = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})

        assert "reddit" in authenticated_client.get(grid).context["configured_platforms"]
        response = authenticated_client.post(grid, {"platform": "reddit"})

        assert response.status_code == 302
        assert response.url == _connect_url(workspace)

    def test_without_a_composio_key_reddit_is_not_connectable(self, authenticated_client, workspace, settings):
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {"reddit": {"composio_api_key": ""}}
        grid = reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})

        assert "reddit" not in authenticated_client.get(grid).context["configured_platforms"]
        with patch.object(RedditProvider, "start_connection") as start:
            response = authenticated_client.post(_connect_url(workspace))

        assert response.status_code == 302
        assert response.url == grid
        start.assert_not_called()

    def test_an_org_entered_key_counts_too(self, authenticated_client, workspace, settings):
        from apps.credentials.models import PlatformCredential, derive_is_configured

        settings.PLATFORM_CREDENTIALS_FROM_ENV = {"reddit": {"composio_api_key": ""}}
        credentials = {"composio_api_key": "ak_org"}
        PlatformCredential.objects.create(
            organization=workspace.organization,
            platform="reddit",
            credentials=credentials,
            is_configured=derive_is_configured("reddit", credentials),
        )

        assert authenticated_client.get(_connect_url(workspace)).status_code == 200

    def test_get_explains_composio_before_anything_happens(self, authenticated_client, workspace):
        with patch.object(RedditProvider, "start_connection") as start:
            response = authenticated_client.get(_connect_url(workspace))

        assert response.status_code == 200
        assert b"Composio" in response.content
        start.assert_not_called()

    @pytest.mark.parametrize(
        "link",
        ["https://connect.composio.dev/link/lk_1", "https://dashboard.composio.dev/link/lk_1"],
    )
    def test_the_page_lets_its_form_follow_the_redirect_to_composio(self, authenticated_client, workspace, link):
        # A browser cancels the redirect after the form, without a word, unless
        # the page's form-action policy names where it leads.
        response = authenticated_client.get(_connect_url(workspace))

        policy = (
            response.headers.get("Content-Security-Policy") or response.headers["Content-Security-Policy-Report-Only"]
        )
        directive = next(part.split() for part in policy.split(";") if part.strip().startswith("form-action"))
        sources = directive[1:]
        assert "'self'" in sources
        host = urlparse(link).hostname
        assert any(
            source.startswith("https://*.") and host.endswith(source.removeprefix("https://*")) for source in sources
        )

    def test_post_sends_the_person_to_the_connect_link(self, authenticated_client, workspace, user):
        with patch.object(
            RedditProvider, "start_connection", return_value=("https://connect.composio.dev/link/lk_1", "ca_abc123")
        ) as start:
            response = authenticated_client.post(_connect_url(workspace))

        assert response.status_code == 302
        assert response.url == "https://connect.composio.dev/link/lk_1"
        composio_user, callback_url = start.call_args.args
        assert composio_user == f"brightbean-{workspace.id}"
        parsed = urlparse(callback_url)
        assert parsed.path == reverse("social_accounts:reddit_callback")
        session = authenticated_client.session[REDDIT_LINK_SESSION_KEY]
        assert session["connected_account_id"] == "ca_abc123"
        assert session["workspace_id"] == str(workspace.id)
        # The state in the callback URL is ours and matches what the session holds.
        from apps.social_accounts.views import _unsign_state

        state = _unsign_state(parse_qs(parsed.query)["state"][0])
        assert state == {
            "workspace_id": str(workspace.id),
            "platform": "reddit",
            "user_id": str(user.id),
            "nonce": session["nonce"],
        }

    def test_a_composio_failure_stays_on_the_page(self, authenticated_client, workspace):
        with patch.object(RedditProvider, "start_connection", side_effect=APIError("down", status_code=502)):
            response = authenticated_client.post(_connect_url(workspace))

        assert response.status_code == 200
        assert "Could not start the Reddit connection. Please try again." in _errors(response)
        assert REDDIT_LINK_SESSION_KEY not in authenticated_client.session

    def test_reconnect_returns_to_the_flow(self, authenticated_client, workspace):
        account = SocialAccount.objects.create(
            workspace=workspace, platform="reddit", account_platform_id="t5_aaa111", account_name="Acme"
        )
        url = reverse("social_accounts:reconnect", kwargs={"workspace_id": workspace.id, "account_id": account.id})

        response = authenticated_client.post(url)

        assert response.status_code == 302
        assert response.url == _connect_url(workspace)


# ----------------------------------------------------------------------
# Coming back from Composio
# ----------------------------------------------------------------------


@pytest.mark.django_db
class TestRedditCallback:
    URL = "/social-accounts/callback/reddit/"

    def _begin(self, client, workspace, user, nonce="nonce-1", connected_account_id="ca_abc123"):
        session = client.session
        session[REDDIT_LINK_SESSION_KEY] = {
            "nonce": nonce,
            "workspace_id": str(workspace.id),
            "connected_account_id": connected_account_id,
        }
        session.save()
        return _sign_state(workspace.id, "reddit", user.id, nonce)

    def test_the_route_is_not_swallowed_by_the_generic_oauth_callback(self):
        assert reverse("social_accounts:reddit_callback") == self.URL

    def test_an_approved_connection_moves_on_to_the_picker(self, authenticated_client, workspace, user):
        state = self._begin(authenticated_client, workspace, user)
        with (
            patch.object(RedditProvider, "connection_status", return_value="ACTIVE") as status,
            patch.object(RedditProvider, "reddit_username", return_value="acme_store"),
            patch.object(RedditProvider, "moderated_subreddits", return_value=MODERATED) as moderated,
        ):
            response = authenticated_client.get(
                self.URL,
                # What Composio appends. The id here is somebody else's: it must be ignored.
                {"state": state, "status": "success", "connected_account_id": "ca_someone_elses"},
            )

        assert response.status_code == 302
        assert response.url == _select_url(workspace)
        status.assert_called_once_with("ca_abc123")
        moderated.assert_called_once_with(TOKEN)
        session = authenticated_client.session
        assert REDDIT_LINK_SESSION_KEY not in session
        assert session[REDDIT_SELECT_SESSION_KEY] == {
            "workspace_id": str(workspace.id),
            "token": TOKEN,
            "subreddits": MODERATED,
        }

    def test_a_cancelled_connection_says_so(self, authenticated_client, workspace, user):
        state = self._begin(authenticated_client, workspace, user)
        with (
            patch.object(RedditProvider, "connection_status", return_value="INITIALIZING"),
            patch.object(RedditProvider, "moderated_subreddits") as moderated,
        ):
            response = authenticated_client.get(self.URL, {"state": state, "status": "failed"})

        assert response.status_code == 302
        assert response.url == reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})
        assert any("was not connected" in message for message in _errors(response))
        moderated.assert_not_called()
        assert REDDIT_SELECT_SESSION_KEY not in authenticated_client.session

    def test_a_callback_nobody_started_is_refused(self, authenticated_client, workspace, user):
        state = _sign_state(workspace.id, "reddit", user.id, "nonce-1")
        with patch.object(RedditProvider, "connection_status") as status:
            response = authenticated_client.get(self.URL, {"state": state, "connected_account_id": "ca_abc123"})

        assert response.status_code == 302
        assert response.url == reverse("dashboard")
        status.assert_not_called()

    @pytest.mark.parametrize("state", ["", "garbage"])
    def test_a_bad_state_is_refused(self, authenticated_client, workspace, user, state):
        self._begin(authenticated_client, workspace, user)
        with patch.object(RedditProvider, "connection_status") as status:
            response = authenticated_client.get(self.URL, {"state": state})

        assert response.status_code == 302
        assert response.url == reverse("dashboard")
        status.assert_not_called()

    def test_a_state_from_another_attempt_is_refused(self, authenticated_client, workspace, user):
        self._begin(authenticated_client, workspace, user, nonce="nonce-1")
        stale = _sign_state(workspace.id, "reddit", user.id, "nonce-0")
        with patch.object(RedditProvider, "connection_status") as status:
            response = authenticated_client.get(self.URL, {"state": stale})

        assert response.url == reverse("dashboard")
        status.assert_not_called()

    def test_a_state_for_another_platform_is_refused(self, authenticated_client, workspace, user):
        self._begin(authenticated_client, workspace, user)
        other = _sign_state(workspace.id, "facebook", user.id, "nonce-1")
        with patch.object(RedditProvider, "connection_status") as status:
            response = authenticated_client.get(self.URL, {"state": other})

        assert response.url == reverse("dashboard")
        status.assert_not_called()

    def test_losing_the_permission_meanwhile_is_refused(self, authenticated_client, workspace, user):
        from apps.members.models import WorkspaceMembership

        state = self._begin(authenticated_client, workspace, user)
        WorkspaceMembership.objects.filter(user=user, workspace=workspace).update(workspace_role="viewer")
        with patch.object(RedditProvider, "connection_status") as status:
            response = authenticated_client.get(self.URL, {"state": state})

        assert response.status_code == 403
        status.assert_not_called()

    def test_anonymous_is_sent_to_log_in(self, client):
        response = client.get(self.URL, {"state": "x"})

        assert response.status_code == 302
        assert "login" in response.url


# ----------------------------------------------------------------------
# Choosing subreddits
# ----------------------------------------------------------------------


@pytest.mark.django_db
class TestSelectSubreddit:
    def _pending(self, client, workspace, subreddits=MODERATED):
        session = client.session
        session[REDDIT_SELECT_SESSION_KEY] = {
            "workspace_id": str(workspace.id),
            "token": TOKEN,
            "subreddits": subreddits,
        }
        session.save()

    def _get_profile(self, banned=()):
        def _fake(provider, access_token):
            name = provider.credentials["subreddit"]
            assert access_token == TOKEN
            return _profile(name, is_banned=name in banned)

        return patch.object(RedditProvider, "get_profile", autospec=True, side_effect=_fake)

    def test_without_a_connection_in_progress_it_sends_you_back(self, authenticated_client, workspace):
        response = authenticated_client.get(_select_url(workspace))

        assert response.status_code == 302
        assert response.url == reverse("social_accounts:connect", kwargs={"workspace_id": workspace.id})

    def test_a_connection_made_for_another_workspace_is_not_usable_here(
        self, authenticated_client, workspace, organization, user
    ):
        from apps.members.models import WorkspaceMembership
        from apps.workspaces.models import Workspace

        other = Workspace.objects.create(name="Other WS", organization=organization)
        WorkspaceMembership.objects.create(user=user, workspace=other, workspace_role="manager")
        self._pending(authenticated_client, workspace)

        with self._get_profile() as get_profile:
            response = authenticated_client.post(_select_url(other), {"selected_subreddits": ["t5_aaa111"]})

        assert response.status_code == 302
        get_profile.assert_not_called()
        assert not SocialAccount.objects.filter(platform="reddit").exists()

    def test_lists_moderated_subreddits_and_marks_connected_ones(self, authenticated_client, workspace):
        SocialAccount.objects.create(
            workspace=workspace, platform="reddit", account_platform_id="t5_aaa111", account_name="Acme"
        )
        self._pending(authenticated_client, workspace)

        response = authenticated_client.get(_select_url(workspace))

        assert response.status_code == 200
        assert response.context["username"] == "acme_store"
        assert [(sub["handle"], sub["already_connected"]) for sub in response.context["subreddits"]] == [
            ("r/Acme", True),
            ("r/acme_sandbox", False),
        ]
        assert b"u/acme_store" in response.content
        boxes = re.findall(rb'<input type="checkbox" name="selected_subreddits"[^>]*>', response.content)
        assert len(boxes) == 2
        assert not any(re.search(rb"\schecked[\s>=]", box) for box in boxes)  # nothing is pre-ticked

    def test_each_ticked_subreddit_becomes_an_account(self, authenticated_client, workspace):
        self._pending(authenticated_client, workspace)

        with self._get_profile():
            response = authenticated_client.post(
                _select_url(workspace), {"selected_subreddits": ["t5_aaa111", "t5_bbb222", "t5_not_offered"]}
            )

        assert response.status_code == 302
        assert response.url == reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
        accounts = {a.account_handle: a for a in SocialAccount.objects.filter(workspace=workspace, platform="reddit")}
        assert set(accounts) == {"r/Acme", "r/acme_sandbox"}
        acme = accounts["r/Acme"]
        assert acme.account_platform_id == "t5_acme"
        assert acme.account_name == "Acme community"
        assert acme.oauth_access_token == TOKEN
        assert acme.oauth_refresh_token == ""
        assert acme.token_expires_at is None
        assert acme.connection_status == SocialAccount.ConnectionStatus.CONNECTED
        assert REDDIT_SELECT_SESSION_KEY not in authenticated_client.session
        assert any("Posts will appear as u/acme_store" in message for message in _errors(response))

    def test_a_typed_subreddit_is_connected_too(self, authenticated_client, workspace):
        self._pending(authenticated_client, workspace, subreddits=[])

        with self._get_profile():
            response = authenticated_client.post(_select_url(workspace), {"other_subreddit": " r/SBCGaming "})

        assert response.status_code == 302
        account = SocialAccount.objects.get(workspace=workspace, platform="reddit")
        assert account.account_handle == "r/SBCGaming"

    def test_a_typed_name_that_repeats_a_ticked_one_connects_once(self, authenticated_client, workspace):
        self._pending(authenticated_client, workspace)

        with self._get_profile() as get_profile:
            authenticated_client.post(
                _select_url(workspace), {"selected_subreddits": ["t5_aaa111"], "other_subreddit": "r/acme"}
            )

        assert get_profile.call_count == 1
        assert SocialAccount.objects.filter(workspace=workspace, platform="reddit").count() == 1

    def test_reconnecting_refreshes_the_account_in_place(self, authenticated_client, workspace):
        existing = SocialAccount.objects.create(
            workspace=workspace,
            platform="reddit",
            account_platform_id="t5_acme",
            account_name="Acme",
            account_handle="r/Acme",
            oauth_access_token="ca_old:acme_store",
            connection_status=SocialAccount.ConnectionStatus.ERROR,
            last_error="gone",
        )
        self._pending(authenticated_client, workspace)

        with self._get_profile():
            authenticated_client.post(_select_url(workspace), {"selected_subreddits": ["t5_aaa111"]})

        existing.refresh_from_db()
        assert SocialAccount.objects.filter(workspace=workspace, platform="reddit").count() == 1
        assert existing.oauth_access_token == TOKEN
        assert existing.connection_status == SocialAccount.ConnectionStatus.CONNECTED
        assert existing.last_error == ""

    @pytest.mark.parametrize("typed", ["not a name", "https://www.reddit.com/r/Acme", "r/"])
    def test_something_that_is_not_a_subreddit_name_is_refused(self, authenticated_client, workspace, typed):
        self._pending(authenticated_client, workspace)

        with self._get_profile() as get_profile:
            response = authenticated_client.post(_select_url(workspace), {"other_subreddit": typed})

        assert response.status_code == 200
        assert response.context["other"] == typed
        get_profile.assert_not_called()
        assert not SocialAccount.objects.filter(platform="reddit").exists()

    def test_choosing_nothing_asks_again(self, authenticated_client, workspace):
        self._pending(authenticated_client, workspace)

        response = authenticated_client.post(_select_url(workspace), {})

        assert response.status_code == 200
        assert "Select at least one subreddit." in _errors(response)
        assert REDDIT_SELECT_SESSION_KEY in authenticated_client.session

    def test_a_subreddit_reddit_will_not_show_is_reported_and_the_rest_connect(self, authenticated_client, workspace):
        self._pending(authenticated_client, workspace)

        def _fake(provider, access_token):
            if provider.credentials["subreddit"] == "nosuchplace":
                raise APIError("Reddit could not find that subreddit or post.", status_code=404)
            return _profile(provider.credentials["subreddit"])

        with patch.object(RedditProvider, "get_profile", autospec=True, side_effect=_fake):
            response = authenticated_client.post(
                _select_url(workspace), {"selected_subreddits": ["t5_aaa111"], "other_subreddit": "nosuchplace"}
            )

        assert response.status_code == 302
        assert any("Could not connect r/nosuchplace" in message for message in _errors(response))
        assert list(SocialAccount.objects.filter(platform="reddit").values_list("account_handle", flat=True)) == [
            "r/Acme"
        ]

    def test_a_subreddit_the_account_is_banned_from_is_not_connected(self, authenticated_client, workspace):
        self._pending(authenticated_client, workspace, subreddits=[])

        with self._get_profile(banned={"SBCGaming"}):
            response = authenticated_client.post(_select_url(workspace), {"other_subreddit": "SBCGaming"})

        assert response.status_code == 200  # stays on the picker: nothing was connected
        assert any("is banned there" in message for message in _errors(response))
        assert not SocialAccount.objects.filter(platform="reddit").exists()
        assert REDDIT_SELECT_SESSION_KEY in authenticated_client.session

    def test_a_viewer_cannot_connect(self, authenticated_client, workspace, user):
        from apps.members.models import WorkspaceMembership

        WorkspaceMembership.objects.filter(user=user, workspace=workspace).update(workspace_role="viewer")
        self._pending(authenticated_client, workspace)

        assert (
            authenticated_client.post(_select_url(workspace), {"selected_subreddits": ["t5_aaa111"]}).status_code == 403
        )
        assert authenticated_client.post(_connect_url(workspace)).status_code == 403


# ----------------------------------------------------------------------
# Disconnecting
# ----------------------------------------------------------------------


@pytest.mark.django_db
class TestRedditDisconnect:
    def _account(self, workspace, subreddit, token=TOKEN):
        return SocialAccount.objects.create(
            workspace=workspace,
            platform="reddit",
            account_platform_id=f"t5_{subreddit.lower()}",
            account_name=subreddit,
            account_handle=f"r/{subreddit}",
            oauth_access_token=token,
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

    def _disconnect(self, client, workspace, account):
        url = reverse("social_accounts:disconnect", kwargs={"workspace_id": workspace.id, "account_id": account.id})
        return client.post(url)

    def test_the_last_account_on_a_connection_deletes_it_at_composio(self, authenticated_client, workspace):
        account = self._account(workspace, "Acme")
        # A different Reddit login: not a reason to keep this one.
        self._account(workspace, "Other", token="ca_zzz999:someone_else")

        with patch.object(RedditProvider, "revoke_token", return_value=True) as revoke:
            response = self._disconnect(authenticated_client, workspace, account)

        assert response.status_code == 302
        revoke.assert_called_once_with(TOKEN)
        assert not SocialAccount.objects.filter(pk=account.pk).exists()

    def test_a_connection_another_subreddit_still_uses_is_kept(self, authenticated_client, workspace, organization):
        from apps.workspaces.models import Workspace

        account = self._account(workspace, "Acme")
        # Same Reddit login, connected in another workspace of the organization.
        sibling = self._account(Workspace.objects.create(name="Second WS", organization=organization), "AcmeDev")

        assert connection_is_shared(account) is True
        with patch.object(RedditProvider, "revoke_token") as revoke:
            self._disconnect(authenticated_client, workspace, account)

        revoke.assert_not_called()
        assert not SocialAccount.objects.filter(pk=account.pk).exists()
        assert connection_is_shared(sibling) is False

    def test_a_composio_failure_does_not_block_the_disconnect(self, authenticated_client, workspace):
        account = self._account(workspace, "Acme")

        with patch.object(RedditProvider, "revoke_token", side_effect=APIError("down", status_code=502)):
            response = self._disconnect(authenticated_client, workspace, account)

        assert response.status_code == 302
        assert not SocialAccount.objects.filter(pk=account.pk).exists()

    def test_the_confirmation_names_composio_and_does_not_claim_a_revocation(self, authenticated_client, workspace):
        self._account(workspace, "Acme")

        response = authenticated_client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))
        text = " ".join(response.content.decode().split())

        assert "This removes the subreddit from BrightBean." in text
        assert "remove Composio in Reddit &rsaquo; Settings &rsaquo; Apps" in text
        assert "revokes BrightBean's access" not in text
        # There is no "BrightBean" app in the person's Reddit settings to remove.
        assert "remove BrightBean in your Reddit settings" not in text
