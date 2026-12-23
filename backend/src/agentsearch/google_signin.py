""""Sign in with Google" for existing workspace members.

Uses the deployment's Google OAuth client (AS_OAUTH_GOOGLE_CLIENT_ID / _SECRET, shared with the connector broker)
and the per-workspace SSO redirect URI `/v1/auth/oidc/callback`: the state record carries `flow = "google"` and the
callback route dispatches on it, so per-workspace OIDC keeps working on the same URI.

Security notes:
- Authorization code + PKCE (S256) + nonce + state. The state record lives in Valkey under the SSO state prefix for
  `sso_state_ttl_s` and is consumed with GETDEL (single use). It is also bound to the browser: start sets an HttpOnly
  cookie scoped to the callback path, whose sha256 is stored in the record and must match at the callback.
- The ID token is verified exactly like per-workspace SSO (sso.validate_id_token: signature from Google's JWKS, iss,
  aud = client id, azp, exp, iat, nonce), and `email_verified` must be true.
- No account is created: the verified email must already be a human member of an active workspace. One match signs
  in; several give a single-use, short-lived pick ticket (fragment only) redeemed by POST /v1/auth/google/choose.
- Workspaces with their own SSO enabled are not reachable through Google sign-in (their admin chose the IdP).
- Sessions and the sign_in audit row are issued by sso.issue_session, the same as SSO logins (label 'google').
"""
import hashlib
import json
import logging
import secrets
import time
from urllib.parse import urlencode
from uuid import UUID

import httpx
import jwt

from agentsearch import db, identity, runlog, sso
from agentsearch.auth import hash_key
from agentsearch.config import settings
from agentsearch.sso import SsoError

log = logging.getLogger(__name__)

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWKS_URI = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
FLOW = "google"
COOKIE = "as_google_signin"
PICK_PREFIX = "google:pick:"
PICK_TTL_S = 300
MAX_WORKSPACES = 50

# Overridable in tests: the transport for the token endpoint call.
_transport: httpx.AsyncBaseTransport | None = None


def client() -> tuple[str, str | None] | None:
    s = settings()
    return (s.oauth_google_client_id, s.oauth_google_client_secret) if s.oauth_google_client_id else None


def enabled() -> bool:
    return client() is not None


def cookie_secure() -> bool:
    return settings().public_api_url.startswith("https://")


def _sha(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()


# ---------------------------------------------------------------- start

async def start(return_to: str | None) -> tuple[str, str]:
    """Returns (Google authorization URL, browser binding value for the cookie)."""
    c = client()
    if c is None:
        raise SsoError("google_not_configured", "Sign in with Google is not set up on this deployment")
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    binding = secrets.token_urlsafe(32)
    record = {"flow": FLOW, "client_id": c[0], "nonce": nonce, "code_verifier": verifier,
              "return_to": sso.safe_return_to(return_to), "binding": _sha(binding), "created": time.time()}
    await runlog.client().set(sso.STATE_PREFIX + hash_key(state), json.dumps(record), ex=settings().sso_state_ttl_s)
    params = {"response_type": "code", "client_id": c[0], "redirect_uri": sso.redirect_uri(),
              "scope": "openid email", "state": state, "nonce": nonce, "prompt": "select_account",
              "code_challenge": sso._b64(hashlib.sha256(verifier.encode()).digest()),
              "code_challenge_method": "S256"}
    return AUTHORIZE_URL + "?" + urlencode(params), binding


# ---------------------------------------------------------------- token

async def exchange_code(client_id: str, secret: str | None, code: str, verifier: str) -> dict:
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": sso.redirect_uri(),
            "code_verifier": verifier, "client_id": client_id}
    if secret:
        data["client_secret"] = secret
    try:
        async with httpx.AsyncClient(timeout=sso.HTTP_TIMEOUT_S, follow_redirects=False, transport=_transport) as c:
            r = await c.post(TOKEN_URL, data=data, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise SsoError("idp_error", f"Google token endpoint unreachable: {type(e).__name__}") from None
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or not isinstance(body, dict):
        err = body.get("error") if isinstance(body, dict) else None
        raise SsoError("idp_error", f"Google refused the code ({err or r.status_code})")
    if not isinstance(body.get("id_token"), str):
        raise SsoError("idp_error", "Google returned no ID token")
    return body


async def verify_id_token(token: str, *, client_id: str, nonce: str) -> dict:
    """Full validation (sso.validate_id_token) against Google's keys, plus a verified email. Returns the claims with
    `email` lower-cased."""
    try:
        iss = jwt.decode(token, options={"verify_signature": False}).get("iss")
    except jwt.PyJWTError:
        raise SsoError("token_invalid", "the ID token is malformed") from None
    if iss not in ISSUERS:  # Google documents both spellings; the signature check below still applies
        raise SsoError("token_invalid", "the ID token was not issued by Google")
    claims = await sso.validate_id_token(token, issuer=iss, client_id=client_id, nonce=nonce, jwks_uri=JWKS_URI)
    email = claims.get("email")
    if not isinstance(email, str) or "@" not in email or len(email) > 320:
        raise SsoError("email_missing", "Google did not send an email address")
    v = claims.get("email_verified")
    if not (v is True or (isinstance(v, str) and v.lower() == "true")):
        raise SsoError("email_unverified", "your Google email address is not verified")
    return {**claims, "email": email.strip().lower()}


# ---------------------------------------------------------------- workspaces

async def memberships(email: str) -> list[dict]:
    """Active workspaces where `email` is a human member: [{tenant_id, workspace, user_id, sso_required}]."""
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT t.id AS tenant_id, t.name AS workspace, u.id AS user_id, "
            "COALESCE(o.enabled, false) AS sso_required "
            "FROM app_user u JOIN tenant t ON t.id = u.tenant_id "
            "LEFT JOIN tenant_oidc o ON o.tenant_id = t.id "
            "WHERE lower(u.email) = %s AND u.kind = 'human' AND t.status = 'active' "
            "ORDER BY t.name LIMIT %s", (email, MAX_WORKSPACES))).fetchall()
    return [dict(r) for r in rows]


def resolve(email: str, rows: list[dict]) -> dict:
    """Decide what a verified email may do: {"kind": "one", "row"} or {"kind": "pick", "rows"}; raises SsoError."""
    usable = [r for r in rows if not r["sso_required"]]
    if not rows:
        raise SsoError("no_workspace", f"No workspace for {email}; ask your admin for an invite")
    if not usable:
        names = ", ".join(r["workspace"] for r in rows)
        raise SsoError("sso_required", f"{names} uses its own single sign-on; sign in with SSO instead")
    if len(usable) == 1:
        return {"kind": "one", "row": usable[0]}
    return {"kind": "pick", "rows": usable}


async def sign_in(row: dict, claims: dict) -> dict:
    async with db.tenant_conn(row["tenant_id"]) as conn:
        if await identity.is_deactivated(conn, row["tenant_id"], claims["email"]):  # deprovisioned (SCIM/directory)
            raise SsoError("account_disabled", "your account has been deactivated by your organisation")
        s = await sso.issue_session(conn, row["tenant_id"], row["user_id"], label="google",
                                    audit=f"google {claims['email']}")
    log.info("google sign_in tenant=%s user=%s", row["tenant_id"], row["user_id"])
    return s


# ---------------------------------------------------------------- callback

async def complete(rec: dict, code: str | None, error: str | None, binding: str | None) -> dict:
    """Finish a Google sign-in whose state record was already consumed. Returns {"fragment": {...}}."""
    if not binding or not secrets.compare_digest(_sha(binding), str(rec.get("binding", ""))):
        raise SsoError("invalid_state", "this sign-in was started in a different browser; start again")
    if error:
        raise SsoError("idp_error", f"Google reported: {error[:100]}")
    if not code or len(code) > 2048:
        raise SsoError("idp_error", "Google sent no authorization code")
    c = client()
    if c is None or c[0] != rec["client_id"]:
        raise SsoError("google_not_configured", "Sign in with Google settings changed during sign-in; start again")
    tokens = await exchange_code(c[0], c[1], code, rec["code_verifier"])
    claims = await verify_id_token(tokens["id_token"], client_id=c[0], nonce=rec["nonce"])
    decision = resolve(claims["email"], await memberships(claims["email"]))
    if decision["kind"] == "one":
        row = decision["row"]
        s = await sign_in(row, claims)
        return {"fragment": {"token": s["token"], "return_to": rec["return_to"], "workspace": row["workspace"]}}
    ticket = secrets.token_urlsafe(32)
    pick = {"email": claims["email"], "sub": str(claims["sub"]), "return_to": rec["return_to"],
            "rows": [{"tenant_id": str(r["tenant_id"]), "workspace": r["workspace"], "user_id": str(r["user_id"])}
                     for r in decision["rows"]], "created": time.time()}
    await runlog.client().set(PICK_PREFIX + hash_key(ticket), json.dumps(pick), ex=PICK_TTL_S)
    return {"fragment": {"pick": ticket, "email": claims["email"],
                         "workspaces": ",".join(r["workspace"] for r in decision["rows"])}}


async def choose(ticket: str, workspace: str) -> dict:
    """Redeem a pick ticket (single use) for a session in one of its workspaces."""
    if not ticket or len(ticket) > 256:
        raise SsoError("invalid_state", "this workspace choice is invalid; sign in again")
    raw = await runlog.client().getdel(PICK_PREFIX + hash_key(ticket))
    if raw is None:
        raise SsoError("invalid_state", "this workspace choice expired or was already used; sign in again")
    pick = json.loads(raw)
    ws = (workspace or "").strip().lower()
    match = next((r for r in pick["rows"] if r["workspace"] == ws), None)
    if match is None:
        raise SsoError("workspace_not_found", "that workspace was not offered for this sign-in")
    # Re-check membership now: the user may have been removed or the workspace suspended since the callback.
    current = {(str(r["tenant_id"]), str(r["user_id"])): r for r in await memberships(pick["email"])}
    row = current.get((match["tenant_id"], match["user_id"]))
    if row is None:
        raise SsoError("no_workspace", f"{pick['email']} is no longer a member of {ws}")
    if row["sso_required"]:
        raise SsoError("sso_required", f"{ws} uses its own single sign-on; sign in with SSO instead")
    s = await sign_in({**row, "tenant_id": UUID(match["tenant_id"]), "user_id": UUID(match["user_id"])},
                      {"email": pick["email"], "sub": pick["sub"]})
    return {"token": s["token"], "return_to": pick["return_to"], "workspace": ws}
