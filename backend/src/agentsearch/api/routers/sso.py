"""OIDC single sign-on routes.

Browser routes (`/v1/auth/oidc/start`, `/v1/auth/oidc/callback`) answer with redirects: to the IdP, then to the web
app's `/auth/callback#ok=1&return_to=...` (or `#error=<code>&message=...`). The session token never
reaches JavaScript: the callback sets it as the HttpOnly session cookie (auth.py), and the web app reads its CSRF token
from GET /v1/auth/session. POST /v1/auth/session turns an API key (the API-key sign-in page, or a key a browser still
holds in localStorage from before #60) into a cookie session bound to that key. JSON routes: tenant-admin SSO config (`/v1/tenant/sso`), its operator twin
(`/v1/operator/tenants/{id}/sso`), and the caller's own sessions (`/v1/auth/sessions`, `/v1/auth/signout`).
"""
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Body, Cookie, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse
from psycopg import AsyncConnection
from pydantic import BaseModel, Field

from agentsearch import audit, auth, db, google_signin, sso
from agentsearch.api import models as m
from agentsearch.auth import require_human, require_operator
from agentsearch.authz import public, require_perm
from agentsearch.config import settings
from agentsearch.tenancy import err
from agentsearch.types import Principal

router = APIRouter()
require_sso = require_perm("sso.manage")
_PUBLIC = [Depends(public("browser sign-in flow"))]


# ---------------------------------------------------------------- models

class SsoConfigOut(BaseModel):
    configured: bool
    issuer: str | None
    client_id: str | None
    client_secret_set: bool = Field(description="whether a client secret is stored; the secret is never returned")
    groups_claim: str
    allowed_domains: list[str] = Field(description="email domains allowed to sign in; empty = any")
    enabled: bool
    redirect_uri: str = Field(description="register this redirect URI at the identity provider")
    sign_in_url: str = Field(description="web sign-in link for this workspace")
    updated_at: datetime | None


class SsoConfigIn(BaseModel):
    issuer: str = Field(max_length=512, description="OIDC issuer URL (https; http only for localhost in dev)")
    client_id: str = Field(max_length=512)
    client_secret: str | None = Field(
        default=None, max_length=2048,
        description="omit to keep the stored secret, \"\" to remove it, or a new value to replace it")
    groups_claim: str = Field(default="groups", max_length=128)
    allowed_domains: list[str] = Field(default_factory=list, max_length=100)
    enabled: bool = False


class SsoTestIn(BaseModel):
    issuer: str | None = Field(default=None, max_length=512, description="test this issuer instead of the saved one")


class SsoCheck(BaseModel):
    name: str
    ok: bool
    detail: str


class SsoTestOut(BaseModel):
    ok: bool
    issuer: str
    checks: list[SsoCheck]


class BrowserSessionIn(BaseModel):
    api_key: str = Field(max_length=256, description="an `ask_...` API key (or a legacy `ass_...` session token)")


class BrowserSessionOut(BaseModel):
    signed_in: bool
    csrf_token: str = Field(description="send as X-CSRF-Token on every non-GET request made with the cookie")
    expires_at: datetime | None
    via: str = Field(description="key | sso | google")


class SessionOut(BaseModel):
    id: m.Id
    prefix: str | None
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime
    current: bool = Field(description="the session making this request")


def _sso_err(e: sso.SsoError):
    status = 503 if e.code.startswith("secret_key") or e.code == "secret_undecryptable" else 400
    return err(status, e.code, e.message)


# ---------------------------------------------------------------- shared config handlers

async def _workspace(conn: AsyncConnection, tenant_id: UUID) -> str:
    t = await (await conn.execute("SELECT name FROM tenant WHERE id = %s", (tenant_id,))).fetchone()
    if t is None:
        raise err(404, "not_found", "tenant not found")
    return t["name"]


async def _get(conn: AsyncConnection, tenant_id: UUID) -> dict:
    ws = await _workspace(conn, tenant_id)
    return sso.public_view(await sso.load_config(conn, tenant_id), ws)


async def _put(conn: AsyncConnection, tenant_id: UUID, b: SsoConfigIn, actor: Principal | None = None) -> dict:
    ws = await _workspace(conn, tenant_id)
    try:
        cfg = await sso.save_config(
            conn, tenant_id, issuer=b.issuer, client_id=b.client_id, client_secret=b.client_secret,
            secret_given="client_secret" in b.model_fields_set and b.client_secret is not None,
            groups_claim=b.groups_claim, allowed_domains=b.allowed_domains, enabled=b.enabled)
    except sso.SsoError as e:
        raise _sso_err(e) from None
    await audit.record(conn, tenant_id, "sso_config_changed", actor=actor, actor_kind=None if actor else "operator",
                       target_type="sso", target_id=tenant_id,
                       details={"issuer": cfg.issuer, "client_id": cfg.client_id, "enabled": cfg.enabled,
                                "allowed_domains": cfg.allowed_domains, "groups_claim": cfg.groups_claim,
                                "client_secret_changed": "client_secret" in b.model_fields_set})
    return sso.public_view(cfg, ws)


async def _delete(conn: AsyncConnection, tenant_id: UUID, actor: Principal | None = None) -> Response:
    await _workspace(conn, tenant_id)
    await conn.execute("DELETE FROM tenant_oidc WHERE tenant_id = %s", (tenant_id,))
    await audit.record(conn, tenant_id, "sso_config_deleted", actor=actor, actor_kind=None if actor else "operator",
                       target_type="sso", target_id=tenant_id)
    return Response(status_code=204)


# ---------------------------------------------------------------- tenant admin

@router.get("/v1/tenant/sso", tags=["sso"], response_model=SsoConfigOut, responses=m.errors(401, 403))
async def get_sso(p: Principal = Depends(require_sso)):
    async with db.tenant_conn(p.tenant_id) as conn:
        return await _get(conn, p.tenant_id)


@router.put("/v1/tenant/sso", tags=["sso"], response_model=SsoConfigOut, responses=m.errors(400, 401, 403, 422, 503))
async def put_sso(b: SsoConfigIn, p: Principal = Depends(require_sso)):
    async with db.tenant_conn(p.tenant_id) as conn:
        return await _put(conn, p.tenant_id, b, p)


@router.delete("/v1/tenant/sso", tags=["sso"], status_code=204, responses=m.errors(401, 403))
async def delete_sso(p: Principal = Depends(require_sso)):
    async with db.tenant_conn(p.tenant_id) as conn:
        return await _delete(conn, p.tenant_id, p)


@router.post("/v1/tenant/sso/test", tags=["sso"], response_model=SsoTestOut, responses=m.errors(401, 403, 404))
async def test_sso(b: SsoTestIn | None = Body(default=None), p: Principal = Depends(require_sso)):
    """Fetch the issuer's discovery document and JWKS now and report each check (200 even when a check fails)."""
    issuer = b.issuer if b and b.issuer else None
    if issuer is None:
        async with db.tenant_conn(p.tenant_id) as conn:
            cfg = await sso.load_config(conn, p.tenant_id)
        if cfg is None:
            raise err(404, "sso_not_configured", "no SSO settings saved; pass an issuer to test")
        issuer = cfg.issuer
    return await sso.test_connection(issuer)


# ---------------------------------------------------------------- operator

@router.get("/v1/operator/tenants/{tenant_id}/sso", tags=["operator"], response_model=SsoConfigOut,
            dependencies=[Depends(require_operator)], responses=m.errors(401, 404))
async def op_get_sso(tenant_id: UUID):
    async with db.system_conn() as conn:
        return await _get(conn, tenant_id)


@router.put("/v1/operator/tenants/{tenant_id}/sso", tags=["operator"], response_model=SsoConfigOut,
            dependencies=[Depends(require_operator)], responses=m.errors(400, 401, 404, 422, 503))
async def op_put_sso(tenant_id: UUID, b: SsoConfigIn):
    async with db.system_conn() as conn:
        return await _put(conn, tenant_id, b)


@router.delete("/v1/operator/tenants/{tenant_id}/sso", tags=["operator"], status_code=204,
               dependencies=[Depends(require_operator)], responses=m.errors(401, 404))
async def op_delete_sso(tenant_id: UUID):
    async with db.system_conn() as conn:
        return await _delete(conn, tenant_id)


# ---------------------------------------------------------------- browser flow

def _to_web_error(e: sso.SsoError) -> RedirectResponse:
    return RedirectResponse(sso.web_callback_url({"error": e.code, "message": e.message}), status_code=302,
                            headers=_NO_STORE)


@router.get("/v1/auth/oidc/start", tags=["sso"], dependencies=_PUBLIC, status_code=302, response_class=RedirectResponse,
            responses={302: {"description": "to the identity provider, or to the web app with #error=<code>"}})
async def oidc_start(workspace: str = Query(max_length=64), return_to: str | None = Query(default=None, max_length=512)):
    """Begin SSO for a workspace: authorization code + PKCE (S256) + state + nonce, kept server-side."""
    try:
        url = await sso.start(workspace, return_to)
    except sso.SsoError as e:
        return _to_web_error(e)
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store",
                                                          "Referrer-Policy": "no-referrer"})


@router.get("/v1/auth/oidc/callback", tags=["sso"], dependencies=_PUBLIC, status_code=302, response_class=RedirectResponse,
            responses={302: {"description": "to the web app: /auth/callback#token=... or #error=<code>"}})
async def oidc_callback(code: str | None = None, state: str | None = None, error: str | None = None,
                        google_binding: str | None = Cookie(default=None, alias=google_signin.COOKIE)):
    """The IdP redirects here (per-workspace SSO and Sign in with Google share this URI; the state record says which
    flow). Validates the ID token and issues an `ass_...` session (or, for Google with several workspaces, a pick)."""
    try:
        rec = await sso.take_state(state)  # consumed first, even if the IdP reports an error
        if rec.get("flow") == google_signin.FLOW:
            fragment = (await google_signin.complete(rec, code, error, google_binding))["fragment"]
        else:
            out = await sso.complete(rec, code, error)
            fragment = {"token": out["token"], "return_to": out["return_to"]}
        token = fragment.pop("token", None)
        if token is not None:
            fragment = {"ok": "1", **fragment}
        resp = RedirectResponse(sso.web_callback_url(fragment), status_code=302, headers=_NO_STORE)
        if token is not None:
            set_session_cookie(resp, token)
    except sso.SsoError as e:
        resp = _to_web_error(e)
    if google_binding is not None:
        resp.delete_cookie(google_signin.COOKIE, path=_callback_cookie_path(), secure=google_signin.cookie_secure(),
                           httponly=True, samesite="lax")
    return resp


# ---------------------------------------------------------------- Sign in with Google

_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _callback_cookie_path() -> str:
    """The Google sign-in binding cookie is sent to the callback only (as the browser sees it: with any prefix)."""
    return settings().base_path + "/v1/auth/oidc/callback"


class GoogleChooseIn(BaseModel):
    ticket: str = Field(max_length=256, description="the `pick` value from the /auth/callback fragment")
    workspace: str = Field(max_length=64)


class GoogleChooseOut(BaseModel):
    return_to: str
    workspace: str


@router.get("/v1/auth/google/start", tags=["sso"], dependencies=_PUBLIC, status_code=302, response_class=RedirectResponse,
            responses={302: {"description": "to accounts.google.com, or to the web app with #error=<code>"}})
async def google_start(return_to: str | None = Query(default=None, max_length=512)):
    """Begin Sign in with Google for an existing workspace member (deployment Google client; code + PKCE + nonce,
    state kept server-side and bound to this browser by an HttpOnly cookie)."""
    try:
        url, binding = await google_signin.start(return_to)
    except sso.SsoError as e:
        return _to_web_error(e)
    resp = RedirectResponse(url, status_code=302, headers=_NO_STORE)
    resp.set_cookie(google_signin.COOKIE, binding, max_age=settings().sso_state_ttl_s, path=_callback_cookie_path(),
                    secure=google_signin.cookie_secure(), httponly=True, samesite="lax")
    return resp


@router.post("/v1/auth/google/choose", tags=["sso"], dependencies=_PUBLIC, response_model=GoogleChooseOut, responses=m.errors(400))
async def google_choose(b: GoogleChooseIn, request: Request, response: Response):
    """After a Google sign-in matched several workspaces: redeem the single-use pick ticket for one of them. Sets the
    session cookie."""
    auth.check_origin(request)
    try:
        out = await google_signin.choose(b.ticket, b.workspace)
    except sso.SsoError as e:
        raise _sso_err(e) from None
    set_session_cookie(response, out.pop("token"))
    response.headers.update(_NO_STORE)
    return out


# ---------------------------------------------------------------- own sessions

@router.get("/v1/auth/sessions", tags=["sso"], response_model=list[SessionOut], responses=m.errors(401, 403))
async def list_sessions(p: Principal = Depends(require_human)):
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            "SELECT id, prefix, created_at, last_used_at, expires_at FROM api_key WHERE tenant_id = %s "
            "AND user_id = %s AND kind = 'session' AND revoked_at IS NULL AND expires_at > now() "
            "ORDER BY created_at DESC", (p.tenant_id, p.user_id))).fetchall()
    return [{**r, "current": r["id"] == p.key_id} for r in rows]


@router.delete("/v1/auth/sessions/{session_id}", tags=["sso"], status_code=204, responses=m.errors(401, 403, 404))
async def revoke_session(session_id: UUID, p: Principal = Depends(require_human)):
    async with db.tenant_conn(p.tenant_id) as conn:
        r = await (await conn.execute(
            "UPDATE api_key SET revoked_at = COALESCE(revoked_at, now()) WHERE id = %s AND tenant_id = %s "
            "AND user_id = %s AND kind = 'session' RETURNING id", (session_id, p.tenant_id, p.user_id))).fetchone()
        if r is not None:
            await audit.record(conn, p.tenant_id, "session_revoked", actor=p, target_type="session",
                               target_id=session_id)
    if r is None:
        raise err(404, "not_found", "session not found")
    return Response(status_code=204)


@router.post("/v1/auth/signout", tags=["sso"], status_code=204, responses=m.errors(401, 403))
async def signout(p: Principal = Depends(require_human)):
    """Revoke the session making this request and clear the session cookie. A no-op for API keys (revoke those
    under /v1/keys)."""
    if p.key_kind == "session" and p.key_id is not None:
        async with db.tenant_conn(p.tenant_id) as conn:
            await conn.execute("UPDATE api_key SET revoked_at = COALESCE(revoked_at, now()) WHERE id = %s "
                               "AND tenant_id = %s AND kind = 'session'", (p.key_id, p.tenant_id))
            await audit.record(conn, p.tenant_id, "sign_out", actor=p, target_type="session", target_id=p.key_id)
    resp = Response(status_code=204)
    clear_session_cookie(resp)
    return resp


# ---------------------------------------------------------------- browser cookie session

def set_session_cookie(resp: Response, token: str, max_age_s: int | None = None) -> None:
    s = settings()
    resp.set_cookie(s.session_cookie_name, token, max_age=max_age_s, path=s.cookie_path, secure=s.cookie_secure(),
                    httponly=True, samesite="lax")


def clear_session_cookie(resp: Response) -> None:
    s = settings()
    resp.delete_cookie(s.session_cookie_name, path=s.cookie_path, secure=s.cookie_secure(), httponly=True, samesite="lax")


def _via(label: str | None, parent: UUID | None) -> str:
    return "key" if parent is not None or label == "api-key" else ("google" if label == "google" else "sso")


@router.get("/v1/auth/session", tags=["sso"], response_model=BrowserSessionOut, responses=m.errors(401))
async def browser_session(request: Request, p: Principal = Depends(require_human)):
    """The browser's cookie session: whether it is signed in, and the CSRF token its unsafe requests must send."""
    token = auth.session_cookie(request)
    if token is None or p.key_kind != "session" or request.headers.get("authorization"):
        raise err(401, "unauthenticated", "no browser session (send the session cookie)")
    async with db.tenant_conn(p.tenant_id) as conn:
        k = await (await conn.execute("SELECT label, parent_key_id FROM api_key WHERE id = %s AND tenant_id = %s",
                                      (p.key_id, p.tenant_id))).fetchone()
    return {"signed_in": True, "csrf_token": auth.csrf_token(token), "expires_at": p.key_expires_at,
            "via": _via(k["label"] if k else None, k["parent_key_id"] if k else None)}


@router.post("/v1/auth/session", tags=["sso"], response_model=BrowserSessionOut, dependencies=_PUBLIC,
             responses=m.errors(401, 403))
async def create_browser_session(b: BrowserSessionIn, request: Request, response: Response):
    """Sign this browser in with an API key: mints a cookie session bound to the key (revoking the key ends it;
    expires after AS_KEY_SESSION_TTL_DAYS). Also the one-time exchange for a token a browser kept in localStorage
    before #60: a legacy `ass_...` session token is replaced by a fresh session (same expiry) and revoked. The key
    itself is never stored in the browser."""
    auth.check_origin(request)
    given = b.api_key.strip()
    try:
        p = await auth.principal_from_key(given)
    except auth.SessionExpired:
        raise err(401, "session_expired", "your session has expired; sign in again") from None
    if p is None or p.kind != "human":
        raise err(401, "unauthenticated", "invalid API key")
    async with db.tenant_conn(p.tenant_id) as conn:
        if p.key_kind == "session":
            k = await (await conn.execute("SELECT label, parent_key_id, expires_at FROM api_key WHERE id = %s",
                                          (p.key_id,))).fetchone()
            s = await sso.issue_session(conn, p.tenant_id, p.user_id, label=k["label"] or "sso",
                                        audit="session exchange (legacy browser storage)",
                                        parent_key_id=k["parent_key_id"], expires_at=k["expires_at"])
            await conn.execute("UPDATE api_key SET revoked_at = COALESCE(revoked_at, now()) WHERE id = %s",
                               (p.key_id,))
            via = _via(k["label"], k["parent_key_id"])
        else:
            s = await sso.issue_session(conn, p.tenant_id, p.user_id, label="api-key", audit="api key sign-in",
                                        parent_key_id=p.key_id, ttl_s=settings().key_session_ttl_days * 86400)
            via = "key"
    set_session_cookie(response, s["token"])
    response.headers.update(_NO_STORE)
    return {"signed_in": True, "csrf_token": auth.csrf_token(s["token"]), "expires_at": s["expires_at"], "via": via}
