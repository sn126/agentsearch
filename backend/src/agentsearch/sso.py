"""OIDC single sign-on: config storage, the authorization-code + PKCE flow, ID token
validation, just-in-time provisioning and session issue.

Security notes:
- The client secret is envelope-encrypted under the tenant's data key (crypto/envelope.py); it
  is never returned by any API (only `client_secret_set`).
- state, nonce, code_verifier and the return path live server-side in Valkey (TTL `sso_state_ttl_s`) and are consumed
  with GETDEL, so a state value works at most once.
- ID tokens are verified with PyJWT against the issuer's JWKS (cached; refetched on an unknown `kid`, at most once
  per JWKS_MIN_REFRESH_S): asymmetric algorithms only (no `none`, no HS*), exact `iss`, `aud` contains the client id,
  `azp` equals the client id when present (required when there are several audiences), `exp`, `iat` not in the
  future and not older than MAX_TOKEN_AGE_S, and `nonce` equal to the stored one.
- Sessions are `ass_...` bearer tokens stored as sha256 in api_key (kind='session', expires_at = now + 12 h).
"""
import base64
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit
from uuid import UUID

import httpx
import jwt
from psycopg import AsyncConnection

from agentsearch import db, identity, runlog
from agentsearch.auth import hash_key, new_session_token
from agentsearch.config import settings
from agentsearch.crypto import envelope

log = logging.getLogger(__name__)

ALLOWED_ALGS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA")
LEEWAY_S = 60
MAX_TOKEN_AGE_S = 600  # an ID token must have been issued within the last 10 minutes
DISCOVERY_TTL_S = 3600
JWKS_TTL_S = 3600
JWKS_MIN_REFRESH_S = 10  # unknown-kid refetches are rate limited per JWKS URL
HTTP_TIMEOUT_S = 5.0
MAX_DOC_BYTES = 512 * 1024
STATE_PREFIX = "oidc:state:"
MAX_GROUPS = 500


class SsoError(Exception):
    """A sign-in failure with a stable code (sent to the web app as #error=<code>)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- secrets

PURPOSE = "oidc_client_secret"


async def encrypt_secret(tenant_id: UUID | str, secret: str, purpose: str = PURPOSE) -> str:
    """Envelope-encrypt under the tenant's data key (crypto/envelope.py)."""
    try:
        return await envelope.encrypt(tenant_id, secret, purpose)
    except envelope.SecretError as e:
        raise SsoError(e.code, e.message) from None


async def decrypt_secret(tenant_id: UUID | str, token: str, purpose: str = PURPOSE) -> str:
    """Envelope format, or a legacy Fernet token (AS_SECRET_KEY) not yet moved by `secrets reencrypt`."""
    try:
        return await envelope.decrypt(tenant_id, token, purpose)
    except envelope.SecretError as e:
        raise SsoError(e.code, e.message) from None


# ---------------------------------------------------------------- config

def redirect_uri() -> str:
    return settings().public_api_url.rstrip("/") + "/v1/auth/oidc/callback"


def web_callback_url(fragment: dict[str, str]) -> str:
    """The web app's landing page; values travel in the fragment so they never reach server logs or Referer."""
    return settings().web_url.rstrip("/") + "/auth/callback#" + urlencode(fragment)


def check_issuer(issuer: str) -> str:
    issuer = (issuer or "").strip().rstrip("/")
    try:
        u = urlsplit(issuer)
    except ValueError:
        u = None
    if u is None or not u.hostname or u.query or u.fragment or u.username or u.password:
        raise SsoError("invalid_issuer", "issuer must be an absolute https URL without query or credentials")
    if u.scheme == "https":
        try:
            ip = ipaddress.ip_address(u.hostname)
        except ValueError:
            ip = None
        if ip is not None and (ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast
                               or ip.is_unspecified) and not ip.is_loopback:
            raise SsoError("invalid_issuer", "issuer must not be a private or link-local address")
        return issuer
    if u.scheme == "http" and settings().sso_allow_http_localhost and _is_loopback(u.hostname):
        return issuer
    raise SsoError("invalid_issuer", "issuer must use https (http is allowed only for localhost in development)")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class OidcConfig:
    tenant_id: UUID
    issuer: str
    client_id: str
    client_secret_enc: str | None
    groups_claim: str
    allowed_domains: list[str]
    enabled: bool
    updated_at: Any = None


async def load_config(conn: AsyncConnection, tenant_id: UUID | str) -> OidcConfig | None:
    r = await (await conn.execute(
        "SELECT tenant_id, issuer, client_id, client_secret_enc, groups_claim, allowed_domains, enabled, updated_at "
        "FROM tenant_oidc WHERE tenant_id = %s", (tenant_id,))).fetchone()
    return OidcConfig(**{**r, "allowed_domains": list(r["allowed_domains"])}) if r else None


def public_view(cfg: OidcConfig | None, workspace: str) -> dict[str, Any]:
    """What admins see. Never includes the secret."""
    base = {"redirect_uri": redirect_uri(),
            "sign_in_url": settings().web_url.rstrip("/") + "/signin?" + urlencode({"workspace": workspace})}
    if cfg is None:
        return {"configured": False, "issuer": None, "client_id": None, "client_secret_set": False,
                "groups_claim": "groups", "allowed_domains": [], "enabled": False, "updated_at": None, **base}
    return {"configured": True, "issuer": cfg.issuer, "client_id": cfg.client_id,
            "client_secret_set": cfg.client_secret_enc is not None, "groups_claim": cfg.groups_claim,
            "allowed_domains": cfg.allowed_domains, "enabled": cfg.enabled, "updated_at": cfg.updated_at, **base}


def _domains(ds: list[str]) -> list[str]:
    out: list[str] = []
    for d in ds:
        d = d.strip().lower().lstrip("@")
        if not d:
            continue
        if "@" in d or "/" in d or " " in d or "." not in d:
            raise SsoError("invalid_domain", f"{d!r} is not a domain name")
        if d not in out:
            out.append(d)
    return out


async def save_config(conn: AsyncConnection, tenant_id: UUID | str, *, issuer: str, client_id: str,
                      client_secret: str | None, secret_given: bool, groups_claim: str, allowed_domains: list[str],
                      enabled: bool) -> OidcConfig:
    """Upsert. `secret_given` False keeps the stored secret; "" clears it; anything else replaces it."""
    issuer = check_issuer(issuer)
    client_id = (client_id or "").strip()
    if not client_id:
        raise SsoError("invalid_client_id", "client_id is required")
    groups_claim = (groups_claim or "groups").strip() or "groups"
    domains = _domains(allowed_domains)
    if secret_given:
        enc = await encrypt_secret(tenant_id, client_secret) if client_secret else None
        await conn.execute(
            """INSERT INTO tenant_oidc (tenant_id, issuer, client_id, client_secret_enc, groups_claim, allowed_domains,
                                        enabled)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id) DO UPDATE SET issuer = EXCLUDED.issuer, client_id = EXCLUDED.client_id,
                 client_secret_enc = EXCLUDED.client_secret_enc, groups_claim = EXCLUDED.groups_claim,
                 allowed_domains = EXCLUDED.allowed_domains, enabled = EXCLUDED.enabled, updated_at = now()""",
            (tenant_id, issuer, client_id, enc, groups_claim, domains, enabled))
    else:
        await conn.execute(
            """INSERT INTO tenant_oidc (tenant_id, issuer, client_id, groups_claim, allowed_domains, enabled)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id) DO UPDATE SET issuer = EXCLUDED.issuer, client_id = EXCLUDED.client_id,
                 groups_claim = EXCLUDED.groups_claim, allowed_domains = EXCLUDED.allowed_domains,
                 enabled = EXCLUDED.enabled, updated_at = now()""",
            (tenant_id, issuer, client_id, groups_claim, domains, enabled))
    cfg = await load_config(conn, tenant_id)
    assert cfg is not None
    return cfg


# ---------------------------------------------------------------- discovery and JWKS

_discovery: dict[str, tuple[float, dict]] = {}
_jwks: dict[str, tuple[float, float, dict]] = {}  # uri -> (expires, fetched_at, jwks)


async def _get_json(url: str) -> dict:
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False) as c:
        r = await c.get(url, headers={"Accept": "application/json"})
    if r.status_code != 200:
        raise SsoError("idp_unreachable", f"GET {url} returned HTTP {r.status_code}")
    if len(r.content) > MAX_DOC_BYTES:
        raise SsoError("idp_unreachable", f"GET {url} returned an oversized document")
    try:
        doc = r.json()
    except ValueError:
        raise SsoError("idp_unreachable", f"GET {url} did not return JSON") from None
    if not isinstance(doc, dict):
        raise SsoError("idp_unreachable", f"GET {url} did not return a JSON object")
    return doc


async def discovery(issuer: str, *, fresh: bool = False) -> dict:
    hit = _discovery.get(issuer)
    if hit and not fresh and hit[0] > time.monotonic():
        return hit[1]
    try:
        doc = await _get_json(issuer + "/.well-known/openid-configuration")
    except httpx.HTTPError as e:
        raise SsoError("idp_unreachable", f"cannot reach the issuer: {type(e).__name__}") from None
    if doc.get("issuer") != issuer:
        raise SsoError("issuer_mismatch", f"discovery document names issuer {doc.get('issuer')!r}, expected {issuer!r}")
    for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(doc.get(k), str) or not doc[k].startswith(("https://", "http://")):
            raise SsoError("idp_misconfigured", f"discovery document lacks {k}")
    _discovery[issuer] = (time.monotonic() + DISCOVERY_TTL_S, doc)
    return doc


async def _fetch_jwks(uri: str) -> dict:
    try:
        doc = await _get_json(uri)
    except httpx.HTTPError as e:
        raise SsoError("idp_unreachable", f"cannot fetch the JWKS: {type(e).__name__}") from None
    if not isinstance(doc.get("keys"), list):
        raise SsoError("idp_misconfigured", "JWKS has no keys")
    now = time.monotonic()
    _jwks[uri] = (now + JWKS_TTL_S, now, doc)
    return doc


async def jwks(uri: str) -> dict:
    hit = _jwks.get(uri)
    if hit and hit[0] > time.monotonic():
        return hit[2]
    return await _fetch_jwks(uri)


def _pick_key(doc: dict, kid: str | None, alg: str) -> jwt.PyJWK | None:
    candidates = []
    for k in doc.get("keys", []):
        if not isinstance(k, dict) or k.get("use", "sig") != "sig":
            continue
        if kid is not None and k.get("kid") != kid:
            continue
        if k.get("kty") == "oct":  # never accept a symmetric key from a JWKS
            continue
        if k.get("alg") is not None and k.get("alg") != alg:
            continue
        try:
            candidates.append(jwt.PyJWK(k, algorithm=alg))
        except jwt.PyJWTError:
            continue
    if kid is None and len(candidates) != 1:
        return None  # without a kid, only an unambiguous single key is acceptable
    return candidates[0] if candidates else None


async def signing_key(uri: str, kid: str | None, alg: str) -> jwt.PyJWK:
    key = _pick_key(await jwks(uri), kid, alg)
    if key is None:
        hit = _jwks.get(uri)
        if hit is None or time.monotonic() - hit[1] >= JWKS_MIN_REFRESH_S:
            key = _pick_key(await _fetch_jwks(uri), kid, alg)  # key rotation: refetch once on an unknown kid
    if key is None:
        raise SsoError("token_invalid", "the ID token is signed with a key the issuer does not publish")
    return key


async def validate_id_token(token: str, *, issuer: str, client_id: str, nonce: str, jwks_uri: str) -> dict:
    """Verify signature, iss, aud, azp, exp, iat, nonce. Returns the claims or raises SsoError(token_invalid)."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise SsoError("token_invalid", "the ID token is malformed") from None
    alg = header.get("alg")
    if alg not in ALLOWED_ALGS:  # rejects none, HS256/384/512 and anything unexpected
        raise SsoError("token_invalid", f"ID token algorithm {alg!r} is not accepted")
    kid = header.get("kid")
    key = await signing_key(jwks_uri, kid if isinstance(kid, str) else None, alg)
    try:
        claims = jwt.decode(
            token, key=key, algorithms=[alg], audience=client_id, issuer=issuer, leeway=LEEWAY_S,
            options={"require": ["iss", "aud", "exp", "iat", "sub"], "verify_signature": True, "verify_exp": True,
                     "verify_iat": True, "verify_aud": True, "verify_iss": True})
    except jwt.PyJWTError as e:
        raise SsoError("token_invalid", f"ID token rejected: {type(e).__name__}: {e}") from None
    now = time.time()
    iat = claims["iat"]
    if not isinstance(iat, (int, float)) or iat > now + LEEWAY_S or iat < now - MAX_TOKEN_AGE_S - LEEWAY_S:
        raise SsoError("token_invalid", "ID token iat is out of range")
    aud = claims["aud"]
    auds = aud if isinstance(aud, list) else [aud]
    azp = claims.get("azp")
    if azp is not None and azp != client_id:
        raise SsoError("token_invalid", "ID token azp does not match the client id")
    if len(auds) > 1 and azp is None:
        raise SsoError("token_invalid", "ID token has several audiences but no azp")
    got = claims.get("nonce")
    if not isinstance(got, str) or not secrets.compare_digest(got.encode(), nonce.encode()):
        raise SsoError("token_invalid", "ID token nonce does not match this sign-in")
    return claims


# ---------------------------------------------------------------- flow state

def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def safe_return_to(path: str | None) -> str:
    """Only same-site absolute paths within the app; anything else falls back to /chat. The result never has the
    public path prefix (the web app's router adds it), and under a prefix it cannot climb out with dot segments."""
    base = settings().base_path
    if path and base:
        if path == base or path.startswith((base + "/", base + "?", base + "#")):
            path = path[len(base):]
            path = path if path.startswith("/") else "/" + path
        if any(unquote(seg) in (".", "..") for seg in re.split(r"[?#]", path, maxsplit=1)[0].split("/")):
            return "/chat"
    if not path or len(path) > 512 or not path.startswith("/") or path.startswith("//") or "\\" in path \
            or any(ord(ch) < 0x20 for ch in path):
        return "/chat"
    return path


async def start(workspace: str, return_to: str | None) -> str:
    """Create the server-side sign-in state and return the IdP authorization URL."""
    async with db.app_conn_no_tenant() as conn:
        t = await (await conn.execute(
            "SELECT id, status FROM tenant WHERE name = %s", ((workspace or "").strip().lower(),))).fetchone()
    if t is None:
        raise SsoError("workspace_not_found", "no workspace with that name")
    if t["status"] != "active":
        raise SsoError("tenant_suspended", "this workspace is suspended")
    async with db.tenant_conn(t["id"]) as conn:
        cfg = await load_config(conn, t["id"])
    if cfg is None or not cfg.enabled:
        raise SsoError("sso_not_configured", "single sign-on is not enabled for this workspace")
    meta = await discovery(cfg.issuer)
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    record = {"tenant_id": str(t["id"]), "issuer": cfg.issuer, "client_id": cfg.client_id, "nonce": nonce,
              "code_verifier": verifier, "return_to": safe_return_to(return_to), "created": time.time()}
    await runlog.client().set(STATE_PREFIX + hash_key(state), json.dumps(record), ex=settings().sso_state_ttl_s)
    params = {"response_type": "code", "client_id": cfg.client_id, "redirect_uri": redirect_uri(),
              "scope": "openid email profile", "state": state, "nonce": nonce, "code_challenge": challenge,
              "code_challenge_method": "S256"}
    ep = meta["authorization_endpoint"]
    return ep + ("&" if "?" in ep else "?") + urlencode(params)


async def take_state(state: str | None) -> dict:
    """Single use: the record is deleted as it is read."""
    if not state or len(state) > 256:
        raise SsoError("invalid_state", "this sign-in link is invalid; start again")
    raw = await runlog.client().getdel(STATE_PREFIX + hash_key(state))
    if raw is None:
        raise SsoError("invalid_state", "this sign-in attempt expired or was already used; start again")
    return json.loads(raw)


async def exchange_code(meta: dict, cfg: OidcConfig, code: str, verifier: str) -> dict:
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(),
            "code_verifier": verifier, "client_id": cfg.client_id}
    auth = None
    if cfg.client_secret_enc:
        secret = await decrypt_secret(cfg.tenant_id, cfg.client_secret_enc)
        methods = meta.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        if "client_secret_basic" in methods:
            auth = httpx.BasicAuth(cfg.client_id, secret)
        else:
            data["client_secret"] = secret
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False) as c:
            r = await c.post(meta["token_endpoint"], data=data, auth=auth, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise SsoError("idp_error", f"token endpoint unreachable: {type(e).__name__}") from None
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or not isinstance(body, dict):
        err = body.get("error") if isinstance(body, dict) else None
        raise SsoError("idp_error", f"the identity provider refused the code ({err or r.status_code})")
    if not isinstance(body.get("id_token"), str):
        raise SsoError("idp_error", "the identity provider returned no ID token")
    return body


def _claim_email(claims: dict, allowed: list[str]) -> str:
    email = claims.get("email")
    if not isinstance(email, str) or "@" not in email or len(email) > 320:
        raise SsoError("email_missing", "the identity provider did not send an email address (scope 'email')")
    email = email.strip().lower()
    if "email_verified" in claims:
        v = claims["email_verified"]
        if not (v is True or (isinstance(v, str) and v.lower() == "true")):
            raise SsoError("email_unverified", "your email address is not verified at the identity provider")
    domain = email.rsplit("@", 1)[1]
    if allowed and domain not in allowed:
        raise SsoError("domain_not_allowed", f"accounts at {domain} may not sign in to this workspace")
    return email


def _claim_groups(claims: dict, name: str) -> list[str]:
    v = claims.get(name)
    if v is None:
        return []
    items = [v] if isinstance(v, str) else v if isinstance(v, list) else []
    out = sorted({g.strip() for g in items if isinstance(g, str) and g.strip() and len(g) <= 256})
    return out[:MAX_GROUPS]


async def provision(tenant_id: UUID, issuer: str, claims: dict, cfg: OidcConfig) -> dict:
    """JIT user (member; admin if the tenant has no human admin), groups replaced from the claim, session issued,
    sign_in audit row written. One transaction."""
    email = _claim_email(claims, cfg.allowed_domains)
    groups = _claim_groups(claims, cfg.groups_claim)
    sub = str(claims["sub"])
    name = claims.get("name") if isinstance(claims.get("name"), str) else None
    async with db.tenant_conn(tenant_id) as conn:
        # Serialise sign-ins per tenant so two first users cannot both become admin.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('sso-provision:' || %s, 0))",
                           (str(tenant_id),))
        if await identity.is_deactivated(conn, tenant_id, email):  # deprovisioned by SCIM or the directory
            raise SsoError("account_disabled", "your account has been deactivated by your organisation")
        u = await (await conn.execute(
            "SELECT id, kind, sso_issuer, sso_subject FROM app_user WHERE email = %s FOR UPDATE", (email,))
        ).fetchone()
        created = False
        if u is None:
            has_admin = await (await conn.execute(
                "SELECT 1 FROM app_user WHERE role = 'admin' AND kind = 'human' LIMIT 1")).fetchone()
            role = "member" if has_admin else "admin"
            u = await (await conn.execute(
                "INSERT INTO app_user (tenant_id, email, display_name, role, sso_issuer, sso_subject) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, kind", (tenant_id, email, name, role, issuer, sub))
            ).fetchone()
            created = True
        else:
            if u["kind"] != "human":
                raise SsoError("account_conflict", "this email belongs to a service account")
            if u["sso_issuer"] == issuer and u["sso_subject"] not in (None, sub):
                raise SsoError("account_conflict",
                               "this email is already linked to a different identity at the identity provider")
            await conn.execute(
                "UPDATE app_user SET sso_issuer = %s, sso_subject = %s, "
                "display_name = COALESCE(display_name, %s) WHERE id = %s", (issuer, sub, name, u["id"]))
        await conn.execute("DELETE FROM group_membership WHERE user_email = %s", (email,))
        for g in groups:
            await conn.execute("INSERT INTO group_membership VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                               (tenant_id, g, email))
        s = await issue_session(conn, tenant_id, u["id"], label="sso", audit=f"sso {issuer}")
    return {"user_id": u["id"], "email": email, "groups": groups, "created": created, **s}


async def issue_session(conn: AsyncConnection, tenant_id: UUID, user_id: UUID, *, label: str, audit: str,
                        parent_key_id: UUID | None = None, ttl_s: float | None = None,
                        expires_at=None) -> dict:
    """A browser session (`ass_...`, kind='session', expires after session_ttl_hours unless `ttl_s`/`expires_at`
    say otherwise) plus its sign_in audit row, on the caller's tenant connection/transaction. Shared by per-workspace
    SSO, Sign in with Google and API-key sign-in (`parent_key_id`: revoking that key ends the session)."""
    from agentsearch.audit import request_id_var
    token = new_session_token()
    ttl = settings().session_ttl_hours * 3600 if ttl_s is None else ttl_s
    k = await (await conn.execute(
        "INSERT INTO api_key (key_hash, tenant_id, user_id, label, prefix, scopes, kind, expires_at, parent_key_id) "
        "VALUES (%s, %s, %s, %s, %s, '{*}', 'session', COALESCE(%s, now() + make_interval(secs => %s)), %s) "
        "RETURNING id, expires_at",
        (hash_key(token), tenant_id, user_id, label, token[:12], expires_at, ttl, parent_key_id))).fetchone()
    await conn.execute(
        "INSERT INTO access_log (tenant_id, actor_user_id, actor_kind, key_id, action, query, request_id) "
        "VALUES (%s, %s, 'human', %s, 'sign_in', %s, %s)", (tenant_id, user_id, k["id"], audit, request_id_var.get()))
    return {"token": token, "session_id": k["id"], "expires_at": k["expires_at"]}


async def callback(code: str | None, state: str | None, error: str | None) -> dict:
    """Complete a sign-in. Returns {token, return_to, ...}; raises SsoError."""
    return await complete(await take_state(state), code, error)  # state consumed first, even on an IdP error


async def complete(rec: dict, code: str | None, error: str | None) -> dict:
    """Finish a per-workspace sign-in whose state record was already consumed."""
    if error:
        raise SsoError("idp_error", f"the identity provider reported: {error[:100]}")
    if not code or len(code) > 2048:
        raise SsoError("idp_error", "the identity provider sent no authorization code")
    tenant_id = UUID(rec["tenant_id"])
    async with db.app_conn_no_tenant() as conn:
        t = await (await conn.execute("SELECT status FROM tenant WHERE id = %s", (tenant_id,))).fetchone()
    if t is None:
        raise SsoError("workspace_not_found", "the workspace no longer exists")
    if t["status"] != "active":
        raise SsoError("tenant_suspended", "this workspace is suspended")
    async with db.tenant_conn(tenant_id) as conn:
        cfg = await load_config(conn, tenant_id)
    if cfg is None or not cfg.enabled or cfg.issuer != rec["issuer"] or cfg.client_id != rec["client_id"]:
        raise SsoError("sso_not_configured", "single sign-on settings changed during sign-in; start again")
    meta = await discovery(cfg.issuer)
    tokens = await exchange_code(meta, cfg, code, rec["code_verifier"])
    claims = await validate_id_token(tokens["id_token"], issuer=cfg.issuer, client_id=cfg.client_id,
                                     nonce=rec["nonce"], jwks_uri=meta["jwks_uri"])
    out = await provision(tenant_id, cfg.issuer, claims, cfg)
    log.info("sso sign_in tenant=%s user=%s created=%s groups=%d", tenant_id, out["user_id"], out["created"],
             len(out["groups"]))
    return {**out, "return_to": rec["return_to"], "tenant_id": tenant_id}


async def test_connection(issuer: str) -> dict:
    """Fetch discovery and JWKS fresh; report each check without echoing documents."""
    checks: list[dict] = []
    ok = True

    def add(name: str, passed: bool, detail: str) -> None:
        nonlocal ok
        ok = ok and passed
        checks.append({"name": name, "ok": passed, "detail": detail})

    try:
        issuer = check_issuer(issuer)
    except SsoError as e:
        add("discovery", False, e.message)
        return {"ok": False, "issuer": issuer, "checks": checks}
    try:
        meta = await discovery(issuer, fresh=True)
        add("discovery", True, f"{issuer}/.well-known/openid-configuration")
        add("issuer_match", True, "the discovery document names this issuer")
    except SsoError as e:
        add("discovery" if e.code != "issuer_mismatch" else "issuer_match", False, e.message)
        return {"ok": False, "issuer": issuer, "checks": checks}
    try:
        doc = await _fetch_jwks(meta["jwks_uri"])
        usable = [k for k in doc["keys"] if isinstance(k, dict) and k.get("kty") in ("RSA", "EC", "OKP")]
        add("jwks", bool(usable), f"{len(usable)} signing key(s) at {meta['jwks_uri']}" if usable
            else "the JWKS has no asymmetric signing keys")
    except SsoError as e:
        add("jwks", False, e.message)
    rtypes = meta.get("response_types_supported") or []
    methods = meta.get("code_challenge_methods_supported")
    code_ok = "code" in rtypes and (methods is None or "S256" in methods)
    add("code_flow", code_ok, "authorization code with PKCE S256 supported" if code_ok
        else f"response_types={rtypes}, code_challenge_methods={methods}")
    return {"ok": ok, "issuer": issuer, "checks": checks}
