"""Sign-in through a generic OpenID Connect provider.

These drive allauth's real login and callback views; only the provider's three
HTTP endpoints are faked, at the ``requests`` level.
"""

import base64
import hashlib
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
import requests
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.models import SocialAccount, SocialApp
from django.contrib.sites.models import Site
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.urls import reverse
from django.utils import timezone

from apps.accounts.adapters import create_account_under_invitation
from apps.accounts.models import User
from apps.members.models import Invitation, OrgMembership
from apps.organizations.models import Organization
from config.settings.oidc import build_oidc_app, check_required_claim, form_action_origins, parse_domains

ISSUER = "https://id.example.test"
LOGIN_URL = "/accounts/oidc/sso/login/"
CALLBACK_URL = "/accounts/oidc/sso/login/callback/"


@pytest.fixture(autouse=True)
def _fresh_rate_limit():
    """Login attempts are counted per IP in the cache, which outlives a test."""
    cache.clear()


class _Response:
    status_code = 200
    ok = True
    headers = {"content-type": "application/json"}

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload

    def raise_for_status(self):
        pass


class FakeProvider:
    def __init__(self):
        self.claims = {"sub": "subject-1", "email": "ada@example.com", "email_verified": True, "name": "Ada Lovelace"}
        self.userinfo_overrides = {}
        self.token_requests = []

    def request(self, session, method, url, **kwargs):
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return _Response(
                {
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "userinfo_endpoint": f"{ISSUER}/userinfo",
                    "jwks_uri": f"{ISSUER}/keys",
                }
            )
        if url == f"{ISSUER}/token":
            self.token_requests.append(kwargs["data"])
            now = int(time.time())
            id_token = jwt.encode(
                {**self.claims, "iss": ISSUER, "aud": "studio", "iat": now, "exp": now + 300},
                "unchecked-key-the-token-comes-straight-from-the-provider",
                algorithm="HS256",
            )
            return _Response({"access_token": "access", "token_type": "Bearer", "id_token": id_token})
        if url == f"{ISSUER}/userinfo":
            return _Response({**self.claims, **self.userinfo_overrides})
        raise AssertionError(f"unexpected request: {method} {url}")


def _configure(settings, **overrides):
    values = {
        "server_url": ISSUER,
        "client_id": "studio",
        "client_secret": "test-only",
        "name": "Acme Login",
        "scopes": "openid profile email",
    }
    app = build_oidc_app(**{**values, **overrides})
    settings.SOCIALACCOUNT_PROVIDERS = {"openid_connect": {"APPS": [app]}}


@pytest.fixture
def provider(monkeypatch, settings):
    fake = FakeProvider()
    monkeypatch.setattr(
        requests.Session, "request", lambda self, method, url, **kw: fake.request(self, method, url, **kw)
    )
    _configure(settings)
    return fake


def _start(client, query=""):
    response = client.post(LOGIN_URL + query)
    assert response.status_code == 302
    return {k: v[0] for k, v in parse_qs(urlparse(response["Location"]).query).items()}


def _sign_in(client, query=""):
    state = _start(client, query)["state"]
    return client.get(CALLBACK_URL, {"code": "the-code", "state": state})


def _existing_user(email="ada@example.com"):
    return User.objects.create_user(email=email, password="local-password-123")


def _logged_in(client):
    return client.session.get("_auth_user_id")


def _invite(client, email="ada@example.com"):
    org = Organization.objects.create(name="Acme")
    invitation = Invitation.objects.create(organization=org, email=email, expires_at=timezone.now() + timedelta(days=7))
    session = client.session
    session["pending_invite_token"] = invitation.token
    session.save()
    return org


def _refusal(response, client):
    assert response.status_code == 302
    assert response["Location"] == reverse("account_login")
    page = client.get(response["Location"])
    return page.content.decode()


@pytest.mark.django_db
class TestAuthorizationRequest:
    def test_goes_to_the_provider_with_state_and_pkce(self, client, provider):
        params = _start(client)

        assert params["client_id"] == "studio"
        assert params["response_type"] == "code"
        assert sorted(params["scope"].split()) == ["email", "openid", "profile"]
        assert params["redirect_uri"] == "http://testserver/accounts/oidc/sso/login/callback/"
        assert params["code_challenge_method"] == "S256"
        assert len(params["state"]) >= 16

    def test_code_is_exchanged_with_the_matching_verifier(self, client, provider):
        params = _start(client)
        client.get(CALLBACK_URL, {"code": "the-code", "state": params["state"]})

        verifier = provider.token_requests[0]["code_verifier"]
        digest = hashlib.sha256(verifier.encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == params["code_challenge"]

    def test_attempts_are_rate_limited(self, client, provider):
        statuses = [client.post(LOGIN_URL).status_code for _ in range(11)]

        assert statuses == [302] * 10 + [429]

    def test_a_get_does_not_start_a_login(self, client, provider):
        response = client.get(LOGIN_URL)

        assert response.status_code == 200
        assert "Location" not in response

    def test_callback_with_an_unknown_state_logs_nobody_in(self, client, provider):
        _start(client)
        client.get(CALLBACK_URL, {"code": "the-code", "state": "forged"})

        assert _logged_in(client) is None
        assert provider.token_requests == []


@pytest.mark.django_db
class TestSignIn:
    def test_creates_an_account_and_links_it(self, client, provider):
        response = _sign_in(client)

        user = User.objects.get(email="ada@example.com")
        assert response["Location"] == "/"
        assert _logged_in(client) == str(user.pk)
        assert user.name == "Ada Lovelace"
        assert list(SocialAccount.objects.values_list("user", "provider", "uid")) == [(user.pk, "sso", "subject-1")]
        assert OrgMembership.objects.filter(user=user).count() == 1

    def test_returning_identity_gets_the_same_account_after_an_email_change(self, client, provider):
        _sign_in(client)
        client.logout()
        provider.claims["email"] = "ada.king@example.com"
        _sign_in(client)

        assert User.objects.count() == 1
        assert _logged_in(client) == str(User.objects.get().pk)

    def test_does_not_take_over_an_existing_account_by_default(self, client, provider):
        user = _existing_user()
        response = _sign_in(client)

        assert "already exists" in _refusal(response, client)
        assert _logged_in(client) is None
        assert not SocialAccount.objects.exists()
        user.refresh_from_db()
        assert user.check_password("local-password-123")

    def test_an_existing_user_can_connect_and_then_sign_in(self, client, provider):
        user = _existing_user()
        User.objects.filter(pk=user.pk).update(tos_accepted_at=timezone.now())
        client.force_login(user)
        state = _start(client, "?process=connect")["state"]
        client.get(CALLBACK_URL, {"code": "the-code", "state": state})
        client.logout()
        _sign_in(client)

        assert _logged_in(client) == str(user.pk)
        assert SocialAccount.objects.get().user == user

    def test_an_unverified_email_gets_no_hint_and_no_account(self, client, provider):
        _existing_user()
        provider.claims["email_verified"] = False
        response = _sign_in(client)

        assert response["Location"] == reverse("socialaccount_signup")
        assert _logged_in(client) is None
        assert not SocialAccount.objects.exists()

    def test_next_is_followed_on_this_site(self, client, provider):
        response = _sign_in(client, "?next=/accounts/settings/")

        assert response["Location"] == "/accounts/settings/"

    def test_next_to_another_site_is_ignored(self, client, provider):
        response = _sign_in(client, "?next=https://evil.example/phish")

        assert response["Location"] == "/"

    def test_userinfo_for_another_subject_is_refused(self, client, provider):
        provider.userinfo_overrides = {"sub": "someone-else"}
        response = _sign_in(client)

        assert "inconsistent user information" in _refusal(response, client)
        assert not User.objects.exists()

    def test_signup_mode_still_applies(self, client, provider, settings):
        settings.SIGNUP_MODE = "closed"
        _sign_in(client)

        assert not User.objects.exists()


@pytest.mark.django_db
class TestLinkByEmail:
    @pytest.fixture(autouse=True)
    def _opt_in(self, provider, settings):
        _configure(settings, link_by_email=True)

    def test_links_an_existing_account_and_drops_its_password(self, client, provider):
        user = _existing_user()
        _sign_in(client)

        assert _logged_in(client) == str(user.pk)
        assert SocialAccount.objects.get().user == user
        user.refresh_from_db()
        assert not user.has_usable_password()

    def test_an_unverified_email_is_not_linked(self, client, provider):
        _existing_user()
        provider.claims["email_verified"] = False
        _sign_in(client)

        assert _logged_in(client) is None
        assert not SocialAccount.objects.exists()

    @pytest.mark.parametrize("flag", ["is_staff", "is_superuser"])
    def test_staff_accounts_are_never_linked(self, client, provider, flag):
        user = _existing_user()
        User.objects.filter(pk=user.pk).update(**{flag: True})
        _sign_in(client)

        assert _logged_in(client) is None
        assert not SocialAccount.objects.exists()
        user.refresh_from_db()
        assert user.check_password("local-password-123")

    def test_a_secondary_address_does_not_link(self, client, provider):
        other = _existing_user("mallory@example.com")
        EmailAddress.objects.create(user=other, email="ada@example.com", verified=False, primary=False)
        _sign_in(client)

        assert _logged_in(client) != str(other.pk)
        assert not SocialAccount.objects.filter(user=other).exists()


@pytest.mark.django_db
class TestAppsFromTheAdmin:
    @pytest.fixture(autouse=True)
    def _admin_app(self, provider, settings):
        settings.SOCIALACCOUNT_PROVIDERS = {}
        app = SocialApp.objects.create(
            provider="openid_connect",
            provider_id="sso",
            name="Admin app",
            client_id="studio",
            secret="test-only",
            settings={"server_url": ISSUER},
        )
        app.sites.add(Site.objects.get_current())

    def test_restrictions_apply_to_them_too(self, client, settings):
        settings.OIDC_ALLOWED_DOMAINS = ["example.org"]
        response = _sign_in(client)

        assert "allowed domain" in _refusal(response, client)
        assert not User.objects.exists()

    def test_they_do_not_link_by_email_unless_they_say_so(self, client):
        _existing_user()
        _sign_in(client)

        assert _logged_in(client) is None
        assert not SocialAccount.objects.exists()


@pytest.mark.django_db
class TestAutoProvisionOff:
    @pytest.fixture(autouse=True)
    def _off(self, settings):
        settings.OIDC_AUTO_PROVISION = False

    def test_unknown_identity_is_refused(self, client, provider):
        response = _sign_in(client)

        assert "Sign-up is closed" in response.content.decode()
        assert _logged_in(client) is None
        assert not User.objects.exists()

    def test_linked_account_signs_in(self, client, provider):
        user = _existing_user()
        SocialAccount.objects.create(user=user, provider="sso", uid="subject-1")
        _sign_in(client)

        assert _logged_in(client) == str(user.pk)

    def test_an_invitation_allows_an_account(self, client, provider):
        org = _invite(client)
        _sign_in(client)

        user = User.objects.get(email="ada@example.com")
        assert list(OrgMembership.objects.filter(user=user).values_list("organization", flat=True)) == [org.pk]
        assert Invitation.objects.get().accepted_at is not None

    def test_an_invitation_used_in_the_meantime_creates_nothing(self, client, provider, rf):
        _invite(client)
        Invitation.objects.update(accepted_at=timezone.now())
        request = rf.get("/")
        request.session = client.session

        with pytest.raises(ImmediateHttpResponse):
            create_account_under_invitation(request, lambda: _existing_user(), invite_required=True)

        assert not User.objects.exists()


@pytest.mark.django_db
class TestAllowedDomains:
    @pytest.fixture(autouse=True)
    def _restrict(self, settings):
        settings.OIDC_ALLOWED_DOMAINS = ["example.com"]

    def test_listed_domain_is_accepted_regardless_of_case(self, client, provider):
        provider.claims["email"] = "ada@Example.COM"
        _sign_in(client)

        assert _logged_in(client) is not None

    @pytest.mark.parametrize("email", ["ada@example.org", "ada@sub.example.com", "ada@evilexample.com"])
    def test_other_domains_are_refused(self, client, provider, email):
        provider.claims["email"] = email
        response = _sign_in(client)

        assert "allowed domain" in _refusal(response, client)
        assert not User.objects.exists()

    def test_unverified_address_on_a_listed_domain_is_refused(self, client, provider):
        provider.claims["email_verified"] = False
        _sign_in(client)

        assert _logged_in(client) is None
        assert not User.objects.exists()

    def test_applies_to_accounts_that_are_already_linked(self, client, provider):
        _sign_in(client)
        client.logout()
        provider.claims["email"] = "ada@example.org"
        _sign_in(client)

        assert _logged_in(client) is None


@pytest.mark.django_db
class TestRequiredClaim:
    @pytest.fixture(autouse=True)
    def _require(self, settings):
        settings.OIDC_REQUIRED_CLAIM = "groups"
        settings.OIDC_REQUIRED_CLAIM_VALUE = "studio"

    @pytest.mark.parametrize("claim", ["studio", ["staff", "studio"], {"studio": {"1": "org"}}])
    def test_matching_claim_is_accepted(self, client, provider, claim):
        provider.claims["groups"] = claim
        _sign_in(client)

        assert _logged_in(client) is not None

    @pytest.mark.parametrize("claim", [None, "studio-admins", ["staff"], {"viewer": {}}, {"studio": False}])
    def test_anything_else_is_refused(self, client, provider, claim):
        provider.claims["groups"] = claim
        response = _sign_in(client)

        assert "does not have access" in _refusal(response, client)
        assert not User.objects.exists()

    def test_refuses_before_linking_an_existing_account(self, client, provider, settings):
        _configure(settings, link_by_email=True)
        user = _existing_user()
        _sign_in(client)

        assert not SocialAccount.objects.exists()
        user.refresh_from_db()
        assert user.check_password("local-password-123")


@pytest.mark.django_db
class TestLoginPage:
    def test_shows_the_labelled_button(self, client, provider):
        page = client.get(reverse("account_login")).content.decode()

        assert "Log in with Acme Login" in page
        assert f'action="{LOGIN_URL}?process=login"' in page

    def test_no_button_and_no_login_route_when_unconfigured(self, client):
        page = client.get(reverse("account_login")).content.decode()

        assert LOGIN_URL not in page
        assert client.post(LOGIN_URL).status_code == 404


class TestBuildOidcApp:
    def _build(self, **overrides):
        values = {
            "server_url": ISSUER,
            "client_id": "studio",
            "client_secret": "test-only",
            "name": "",
            "scopes": "openid,email",
        }
        return build_oidc_app(**{**values, **overrides})

    def test_off_when_nothing_is_set(self):
        assert self._build(server_url="", client_id="", client_secret="") is None

    def test_partial_configuration_stops_the_start(self):
        with pytest.raises(ImproperlyConfigured, match="OIDC_CLIENT_SECRET"):
            self._build(client_secret="")

    @pytest.mark.parametrize("url", ["id.example.test", "http://id.example.test", "https://me:pw@id.example.test"])
    def test_server_url_must_be_https_without_credentials(self, url):
        with pytest.raises(ImproperlyConfigured, match="https"):
            self._build(server_url=url)

    @pytest.mark.parametrize("url", ["http://localhost:8080", "http://id.localhost:9000"])
    def test_plain_http_is_fine_on_this_machine(self, url):
        assert self._build(server_url=url)["settings"]["server_url"] == url

    def test_openid_scope_is_required(self):
        with pytest.raises(ImproperlyConfigured, match="openid"):
            self._build(scopes="profile email")

    def test_defaults(self):
        app = self._build()

        assert app["name"] == "SSO"
        assert app["settings"]["scope"] == ["openid", "email"]
        assert app["settings"]["oauth_pkce_enabled"] is True
        assert app["settings"]["email_authentication"] is False


class TestSettingsParsing:
    def test_form_action_origins(self):
        origins = form_action_origins(
            "https://id.example.test:8443/realms/main",
            "https://login.example.test/x, https://id.example.test:8443",
        )

        assert origins == ("https://id.example.test:8443", "https://login.example.test")

    def test_a_bad_form_action_origin_stops_the_start(self):
        with pytest.raises(ImproperlyConfigured, match="login.example.test"):
            form_action_origins(ISSUER, "login.example.test")

    def test_domains_are_normalised(self):
        assert parse_domains(" @Example.com, ,sub.example.ORG,@") == ["example.com", "sub.example.org"]

    @pytest.mark.parametrize(("claim", "value"), [("groups", ""), ("", "studio")])
    def test_half_a_claim_restriction_stops_the_start(self, claim, value):
        with pytest.raises(ImproperlyConfigured):
            check_required_claim(claim, value)
