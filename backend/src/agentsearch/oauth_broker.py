"""OAuth broker for "Sign in with <provider>" connectors.

The OAuth client per provider belongs to the deployment (settings), never to a tenant. The flow is authorization
code + PKCE (S256); the state record lives in Valkey for `oauth_state_ttl_s`, bound to tenant, user, kind, name,
schedule and (for a reconnect) connector id, and is consumed with GETDEL so it works once.

Security notes:
- Tokens never travel in URLs: the callback redirects to the web app with only `connected=<id>` or
  `connect_error=<code>`. The refresh token is stored encrypted in the connector config (`oauth` blob); connector
  subprocesses only ever receive a short-lived access token.
- Log lines name providers, tenants and connectors, never token values or provider response bodies.
- The account email is read from the ID token returned by the token endpoint over TLS (back channel, OIDC Core
  3.1.3.7), or from the userinfo endpoint.
"""
import base64
import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx

from agentsearch import runlog
from agentsearch.auth import hash_key
from agentsearch.config import settings

log = logging.getLogger(__name__)

KNOWN_PROVIDERS = ("google", "mock")
STATE_PREFIX = "connect:state:"
HTTP_TIMEOUT_S = 10.0
GOOGLE = {"authorize": "https://accounts.google.com/o/oauth2/v2/auth", "token": "https://oauth2.googleapis.com/token",
          "revoke": "https://oauth2.googleapis.com/revoke",
          "userinfo": "https://openidconnect.googleapis.com/v1/userinfo"}

# Overridable in tests: the transport for every provider call.
_transport: httpx.AsyncBaseTransport | None = None


class OAuthError(Exception):
    """A connect failure with a stable code (sent to the web app as connect_error=<code>)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class ReauthRequired(OAuthError):
    """The provider refused the refresh token (invalid_grant): the grant was revoked or expired."""

    def __init__(self, message: str = "Access was revoked; reconnect"):
        super().__init__("needs_reauth", message)


@dataclass(frozen=True)
class Provider:
    name: str
    client_id: str
    client_secret: str | None
    authorize_url: str
    token_url: str
    revoke_url: str | None = None
    userinfo_url: str | None = None
    extra: dict[str, str] = field(default_factory=dict)


def registry() -> dict[str, Provider | None]:
    """Every known provider; None = not configured on this deployment (no client id)."""
    s = settings()
    out: dict[str, Provider | None] = {name: None for name in KNOWN_PROVIDERS}
    if s.oauth_google_client_id:
        out["google"] = Provider("google", s.oauth_google_client_id, s.oauth_google_client_secret,
                                 GOOGLE["authorize"], GOOGLE["token"], GOOGLE["revoke"], GOOGLE["userinfo"],
                                 {"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"})
    if s.oauth_mock_issuer and s.oauth_mock_client_id:
        iss = s.oauth_mock_issuer.rstrip("/")
        out["mock"] = Provider("mock", s.oauth_mock_client_id, s.oauth_mock_client_secret, f"{iss}/authorize",
                               f"{iss}/token", None, f"{iss}/userinfo")
    return out


def overrides() -> dict[str, str]:
    pairs = (p.split("=", 1) for p in settings().oauth_provider_overrides.split(",") if "=" in p)
    return {a.strip(): b.strip() for a, b in pairs if a.strip() and b.strip()}


def resolve(name: str) -> str:
    """The provider actually used for a manifest's provider name (AS_OAUTH_PROVIDER_OVERRIDES)."""
    return overrides().get(name, name)


def provider(name: str) -> Provider | None:
    return registry().get(resolve(name))


def redirect_uri() -> str:
    return settings().public_api_url.rstrip("/") + "/v1/connectors/oauth/callback"


def web_redirect(**params: str) -> str:
    return settings().web_url.rstrip("/") + "/connectors?" + urlencode(params)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False, transport=_transport)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


# ---------------------------------------------------------------- authorization

async def authorize_url(prov: Provider, scopes: list[str], record: dict[str, Any]) -> str:
    """Store the state record (with a fresh PKCE verifier) and return the provider's authorization URL."""
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    record = {**record, "provider": prov.name, "client_id": prov.client_id, "scopes": scopes,
              "code_verifier": verifier, "created": time.time()}
    await runlog.client().set(STATE_PREFIX + hash_key(state), json.dumps(record), ex=settings().oauth_state_ttl_s)
    params = {"response_type": "code", "client_id": prov.client_id, "redirect_uri": redirect_uri(),
              "scope": " ".join(scopes), "state": state,
              "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
              **prov.extra}
    return prov.authorize_url + ("&" if "?" in prov.authorize_url else "?") + urlencode(params)


async def take_state(state: str | None) -> dict:
    """Single use: the record is deleted as it is read."""
    if not state or len(state) > 256:
        raise OAuthError("invalid_state", "this connect link is invalid; start again")
    raw = await runlog.client().getdel(STATE_PREFIX + hash_key(state))
    if raw is None:
        raise OAuthError("invalid_state", "this connect attempt expired or was already used; start again")
    return json.loads(raw)


async def exchange_code(prov: Provider, code: str, verifier: str) -> dict:
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(),
            "code_verifier": verifier, "client_id": prov.client_id}
    if prov.client_secret:
        data["client_secret"] = prov.client_secret
    try:
        async with _client() as c:
            r = await c.post(prov.token_url, data=data, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise OAuthError("exchange_failed", f"token endpoint unreachable: {type(e).__name__}") from None
    body = _json(r)
    if r.status_code != 200 or not isinstance(body.get("access_token"), str):
        raise OAuthError("exchange_failed", f"the provider refused the code ({body.get('error') or r.status_code})")
    return body


def _json(r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _id_token_claims(token: Any) -> dict:
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    part = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except ValueError:
        return {}
    return claims if isinstance(claims, dict) else {}


async def account_email(prov: Provider, tokens: dict) -> str | None:
    email = _id_token_claims(tokens.get("id_token")).get("email")
    if not isinstance(email, str) and prov.userinfo_url:
        try:
            async with _client() as c:
                r = await c.get(prov.userinfo_url, headers={"Authorization": f"Bearer {tokens['access_token']}"})
            email = _json(r).get("email") if r.status_code == 200 else None
        except httpx.HTTPError:
            email = None
    return email.strip().lower() if isinstance(email, str) and "@" in email else None


# ---------------------------------------------------------------- refresh and revoke

async def refresh(provider_name: str, refresh_token: str) -> str:
    """Exchange the stored refresh token for an access token. ReauthRequired on invalid_grant (revoked/expired);
    OAuthError("refresh_failed") on anything else (transient: retry later)."""
    prov = registry().get(provider_name)
    if prov is None:
        raise OAuthError("refresh_failed", f"OAuth provider {provider_name} is not configured on this deployment")
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": prov.client_id}
    if prov.client_secret:
        data["client_secret"] = prov.client_secret
    try:
        async with _client() as c:
            r = await c.post(prov.token_url, data=data, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise OAuthError("refresh_failed", f"token endpoint unreachable: {type(e).__name__}") from None
    body = _json(r)
    if r.status_code == 200 and isinstance(body.get("access_token"), str):
        return body["access_token"]
    if body.get("error") == "invalid_grant":
        log.info("oauth refresh refused (invalid_grant) provider=%s", provider_name)
        raise ReauthRequired()
    raise OAuthError("refresh_failed", f"the provider refused the refresh ({body.get('error') or r.status_code})")


async def revoke(provider_name: str, token: str) -> None:
    """Best effort; never raises."""
    prov = registry().get(provider_name)
    if prov is None or not prov.revoke_url:
        return
    try:
        async with _client() as c:
            await c.post(prov.revoke_url, data={"token": token})
    except httpx.HTTPError as e:
        log.info("oauth revoke failed provider=%s: %s", provider_name, type(e).__name__)
