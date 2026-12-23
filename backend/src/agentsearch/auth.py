"""Credentials -> Principal.

Two ways in:
- `Authorization: Bearer <ask_ API key | ass_ session token>`: non-browser clients (and the operator token). Not
  ambient, so no CSRF check.
- The browser session cookie (AS_SESSION_COOKIE_NAME, HttpOnly, SameSite=Lax): only `kind='session'`
  tokens. Unsafe methods (anything but GET/HEAD/OPTIONS) must carry `X-CSRF-Token` equal to `csrf_token(session)`
  (a one-way function of the HttpOnly token, so a page that cannot read the cookie cannot compute it; the web app
  gets it from GET /v1/auth/session), and an Origin header, when sent, must be an allowed origin.
Every dependency here carries a `policy` attribute for the route-policy matrix (authz.py).
"""
import hashlib
import secrets
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from agentsearch import acl, authz, db
from agentsearch.config import settings
from agentsearch.types import Principal

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
CSRF_HEADER = "x-csrf-token"


# auto_error=False: missing credentials produce our own 401 error envelope instead of FastAPI's default.
api_key_scheme = HTTPBearer(scheme_name="ApiKey", auto_error=False,
                            description="Tenant API key (`ask_...`) or SSO session token (`ass_...`). Send `Authorization: Bearer <key>`.")
operator_scheme = HTTPBearer(scheme_name="OperatorToken", auto_error=False,
                             description="Deployment operator token (AS_ADMIN_TOKEN).")


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    return "ask_" + secrets.token_urlsafe(32)


def new_session_token() -> str:
    return "ass_" + secrets.token_urlsafe(32)


class SessionExpired(Exception):
    """The bearer is an SSO session token past its expires_at (401 session_expired)."""


async def principal_from_key(key: str) -> Principal | None:
    """None for unknown, revoked or suspended-tenant keys; raises SessionExpired for an expired session."""
    async with db.app_conn_no_tenant() as conn:
        row = await (
            await conn.execute(
                "SELECT k.id, k.tenant_id, k.user_id, k.scopes, k.kind, k.expires_at, "
                "(k.expires_at IS NOT NULL AND k.expires_at <= now()) AS expired "
                "FROM api_key k JOIN tenant t ON t.id = k.tenant_id "
                "WHERE k.key_hash = %s AND k.revoked_at IS NULL AND t.status = 'active' "
                "AND (k.parent_key_id IS NULL OR EXISTS (SELECT 1 FROM api_key pk WHERE pk.id = k.parent_key_id "
                "AND pk.revoked_at IS NULL AND (pk.expires_at IS NULL OR pk.expires_at > now())))",
                (hash_key(key),))
        ).fetchone()
        if row is None:
            return None
        if row["expired"]:
            raise SessionExpired()
        await conn.execute(
            "UPDATE api_key SET last_used_at = now() WHERE key_hash = %s "
            "AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')", (hash_key(key),))
    async with db.tenant_conn(row["tenant_id"]) as conn:
        p = await acl.principals_for(conn, row["tenant_id"], row["user_id"])
    return p.model_copy(update={"scopes": frozenset(row["scopes"]), "key_id": row["id"], "key_kind": row["kind"],
                                "key_expires_at": row["expires_at"]})


def csrf_token(session_token: str) -> str:
    return hashlib.sha256(f"agentsearch-csrf:{session_token}".encode()).hexdigest()


def allowed_origins() -> set[str]:
    s = settings()
    out = {o.rstrip("/") for o in s.cors_origin_list()}
    for u in (s.public_api_url, s.web_url):
        parts = urlsplit(u)
        out.add(f"{parts.scheme}://{parts.netloc}")
    return out


def _csrf_fail(message: str) -> HTTPException:
    return HTTPException(403, detail={"code": "csrf_failed", "message": message})


def check_origin(request: Request) -> None:
    """Origin (or, without it, Referer) must be an allowed origin when present."""
    origin = request.headers.get("origin")
    if origin is None and request.headers.get("referer"):
        r = urlsplit(request.headers["referer"])
        origin = f"{r.scheme}://{r.netloc}"
    if origin is not None and origin.rstrip("/") not in allowed_origins():
        raise _csrf_fail("cross-origin request refused")


def check_csrf(request: Request, session_token: str) -> None:
    if request.method in SAFE_METHODS:
        return
    check_origin(request)
    given = request.headers.get(CSRF_HEADER, "")
    if not given or not secrets.compare_digest(given.encode(), csrf_token(session_token).encode()):
        raise _csrf_fail("missing or wrong X-CSRF-Token (fetch it from GET /v1/auth/session)")


def session_cookie(request: Request) -> str | None:
    v = request.cookies.get(settings().session_cookie_name)
    return v.strip() if v and v.strip() else None


async def _resolve(token: str, *, session_only: bool) -> Principal:
    try:
        p = await principal_from_key(token)
    except SessionExpired:
        raise HTTPException(401, detail={"code": "session_expired",
                                         "message": "your session has expired; sign in again"}) from None
    if p is None or (session_only and p.key_kind != "session"):
        raise HTTPException(401, detail={"code": "unauthenticated", "message": "invalid API key or session"})
    return p


async def require_principal(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(api_key_scheme)) -> Principal:
    if creds is not None and creds.credentials.strip():
        return await _resolve(creds.credentials.strip(), session_only=False)
    token = session_cookie(request)
    if token is None:
        raise HTTPException(401, detail={"code": "unauthenticated", "message": "Bearer API key required"})
    p = await _resolve(token, session_only=True)
    check_csrf(request, token)
    return p


require_principal.policy = "authenticated"  # type: ignore[attr-defined]


async def principal_for_user(tenant_id: UUID, user_id: UUID) -> Principal:
    """Recompute a principal inside workflows/activities (fresh group expansion each time)."""
    async with db.tenant_conn(tenant_id) as conn:
        return await acl.principals_for(conn, tenant_id, user_id)


def require_scope(*scopes: str):
    """Dependency: the caller's role grants the permission behind these scopes (authz.py: "connectors.read" for
    connectors:read, "content" for everything else), and the key carries one of `scopes` (or `*`). 403
    insufficient_scope otherwise. Service-account keys carry explicit scopes; human keys are `*`."""
    perm = "connectors.read" if set(scopes) <= {"connectors:read"} else "content"

    async def dep(p: Principal = Depends(require_principal)) -> Principal:
        authz.check(p, perm)
        if "*" not in p.scopes and not (p.scopes & set(scopes)):
            raise HTTPException(403, detail={
                "code": "insufficient_scope",
                "message": f"this key lacks the required scope (needs one of: {', '.join(scopes)})",
                "details": {"required": list(scopes), "granted": sorted(p.scopes)}})
        return p
    dep.required_scopes = scopes  # type: ignore[attr-defined]
    dep.policy = perm  # type: ignore[attr-defined]
    return dep


async def require_human(p: Principal = Depends(require_principal)) -> Principal:
    """The caller's own things (keys, sessions, onboarding): any human role."""
    if p.kind != "human":
        raise HTTPException(403, detail={"code": "forbidden", "message": "not available to service accounts"})
    return authz.check(p, "self")


require_human.policy = "self"  # type: ignore[attr-defined]


async def require_admin(p: Principal = Depends(require_principal)) -> Principal:
    """The full tenant-admin role (members, connectors, workspace). Narrower duties use authz.require_perm."""
    if p.role != "admin" or p.kind != "human":
        raise HTTPException(403, detail={"code": "forbidden", "message": "tenant admin role required",
                                         "details": {"required_permission": "admin", "role": p.role}})
    return p


require_admin.policy = "admin"  # type: ignore[attr-defined]


async def require_operator(creds: HTTPAuthorizationCredentials | None = Depends(operator_scheme)) -> None:
    token = settings().admin_token
    if not token:
        raise HTTPException(404, detail={"code": "not_found", "message": "not found"})
    given = creds.credentials if creds else ""
    if not secrets.compare_digest(given.strip().encode(), token.encode()):
        raise HTTPException(401, detail={"code": "unauthenticated", "message": "invalid operator token"})


require_operator.policy = "operator"  # type: ignore[attr-defined]


class OperatorOrAdmin:
    """Result of require_operator_or_admin: `principal` is None when the caller is the operator."""

    def __init__(self, principal: Principal | None):
        self.principal = principal

    @property
    def is_operator(self) -> bool:
        return self.principal is None


async def require_operator_or_admin(
        request: Request,
        op: HTTPAuthorizationCredentials | None = Depends(operator_scheme),
        key: HTTPAuthorizationCredentials | None = Depends(api_key_scheme)) -> OperatorOrAdmin:
    """The operator token (AS_ADMIN_TOKEN), or a human tenant admin's key. 401 without valid credentials, 403
    `forbidden` for members and service accounts. Both schemes read the same Authorization header; the schemes
    are separate dependencies only so that OpenAPI lists both."""
    given = (op.credentials if op else "").strip()
    token = settings().admin_token
    if given and token and secrets.compare_digest(given.encode(), token.encode()):
        return OperatorOrAdmin(None)
    p = await require_principal(request, key)
    if p.role != "admin" or p.kind != "human":
        raise HTTPException(403, detail={"code": "forbidden", "message": "tenant admin or operator required",
                                         "details": {"required_permission": "admin", "role": p.role}})
    return OperatorOrAdmin(p)


require_operator_or_admin.policy = "operator_or_admin"  # type: ignore[attr-defined]
