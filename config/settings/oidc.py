"""Generic OpenID Connect sign-in, built from the ``OIDC_*`` environment variables.

The feature is off unless ``OIDC_SERVER_URL``, ``OIDC_CLIENT_ID`` and
``OIDC_CLIENT_SECRET`` are all set. It is wired into django-allauth's
``openid_connect`` provider; the restrictions on who may use it are enforced in
``apps.accounts.adapters``.
"""

from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured

# Part of the callback URL and stored on every linked account, so not configurable:
# changing it would orphan existing links.
OIDC_PROVIDER_ID = "sso"


def build_oidc_app(*, server_url, client_id, client_secret, name, scopes, link_by_email=False, allow_http=False):
    """The allauth app entry for the identity provider, or None when unconfigured.

    A half-filled configuration raises instead of silently leaving the button out.
    """
    required = {
        "OIDC_SERVER_URL": server_url,
        "OIDC_CLIENT_ID": client_id,
        "OIDC_CLIENT_SECRET": client_secret,
    }
    missing = [key for key, value in required.items() if not value]
    if len(missing) == len(required):
        return None
    if missing:
        raise ImproperlyConfigured(f"OIDC sign-in is partly configured; also set {', '.join(missing)}.")

    parsed = urlparse(server_url)
    host = parsed.hostname or ""
    local = host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost")
    schemes = {"https", "http"} if allow_http or local else {"https"}
    # The ID token is taken from the token endpoint without a signature check,
    # so TLS is what protects it.
    if parsed.scheme not in schemes or not host or parsed.username or parsed.password:
        raise ImproperlyConfigured("OIDC_SERVER_URL must be an https:// URL without credentials in it.")

    scope = scopes.replace(",", " ").split()
    if "openid" not in scope:
        raise ImproperlyConfigured("OIDC_SCOPES must include openid.")

    return {
        "provider_id": OIDC_PROVIDER_ID,
        "name": name or "SSO",
        "client_id": client_id,
        "secret": client_secret,
        "settings": {
            # Set explicitly so it only depends on OIDC_LINK_BY_EMAIL.
            "email_authentication": link_by_email,
            "server_url": server_url,
            "scope": scope,
            "oauth_pkce_enabled": True,
        },
    }


def form_action_origins(server_url, extra):
    """Origins the login form may be redirected to: the issuer's, plus ``extra``."""
    origins = []
    for url in [server_url, *extra.replace(",", " ").split()]:
        parsed = urlparse(url)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc or "@" in parsed.netloc:
            raise ImproperlyConfigured(f"OIDC_FORM_ACTION_ORIGINS has an invalid origin: {url!r}")
        origins.append(f"{parsed.scheme}://{parsed.netloc}")
    return tuple(dict.fromkeys(origins))


def parse_domains(value):
    return [d.strip().lower().lstrip("@") for d in value.split(",") if d.strip().lstrip("@")]


def check_required_claim(claim, value):
    if bool(claim) != bool(value):
        raise ImproperlyConfigured("Set OIDC_REQUIRED_CLAIM and OIDC_REQUIRED_CLAIM_VALUE together.")
