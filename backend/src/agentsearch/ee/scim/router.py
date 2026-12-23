"""SCIM 2.0 service provider (RFC 7643/7644) for IdP push provisioning: Entra ID, Okta, generic.

Mounted at /scim/v2 with its own auth: `Authorization: Bearer <scim token>`; the token names the tenant and the
IdP (`source`). Only the token's SHA-256 is stored (scim_token, migration 0032). Responses use
application/scim+json and SCIM error bodies; these routes are not in the product OpenAPI document.

Mapping into the identity graph (agentsearch.identity):
  User  -> principal(kind user, key user:<userName>), aliases (scim, id), (<source>, externalId) and, when the
           primary email differs from userName, an alias key user:<email>. active=false (or DELETE) deactivates
           the principal and revokes the account's API keys and sessions at once.
  Group -> principal(kind group, key group:entra:<externalId> for Entra, group:<source>:<externalId> for others
           with an externalId, else group:scim:<id>), members as membership edges with source 'scim'
           (nested groups allowed). The key is fixed at creation; displayName changes do not change grants.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from psycopg import AsyncConnection
from pydantic import BaseModel

from agentsearch import audit, db, identity
from agentsearch.authz import public, require_perm
from agentsearch.config import settings
from agentsearch.ee.scim import filter as F
from agentsearch.ee.scim import patch as P
from agentsearch.types import Principal

log = logging.getLogger("agentsearch.scim")

USER = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP = "urn:ietf:params:scim:schemas:core:2.0:Group"
ENTERPRISE = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
PATCHOP = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
MEDIA = "application/scim+json"
MAX_COUNT = 200
MAIL_ALIAS = "scim:mail"  # alias source for a user's primary email when it differs from userName

router = APIRouter(prefix="/scim/v2", include_in_schema=False,
                   dependencies=[Depends(public("SCIM bearer token, checked per request by _auth"))])
require_scim = require_perm("scim.manage")
admin_router = APIRouter(prefix="/v1/tenant/scim-tokens", tags=["tenant"], dependencies=[Depends(require_scim)])
routers = [router, admin_router]


class ScimError(Exception):
    def __init__(self, status: int, detail: str, scim_type: str | None = None):
        super().__init__(detail)
        self.status, self.detail, self.scim_type = status, detail, scim_type


def scim_response(body: Any, status: int = 200, headers: dict | None = None) -> Response:
    if body is None:
        return Response(status_code=status, headers=headers)
    return JSONResponse(body, status_code=status, media_type=MEDIA, headers=headers)


def error_response(e: ScimError) -> Response:
    body = {"schemas": [ERROR], "status": str(e.status), "detail": e.detail}
    if e.scim_type:
        body["scimType"] = e.scim_type
    return scim_response(body, e.status)


@dataclass
class Ctx:
    tenant_id: UUID
    source: str
    token_id: UUID
    base: str


def hash_token(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


async def _auth(request: Request) -> Ctx:
    h = request.headers.get("authorization", "")
    scheme, _, tok = h.partition(" ")
    if scheme.lower() != "bearer" or not tok.strip():
        raise ScimError(401, "bearer token required")
    async with db.app_conn_no_tenant() as conn:
        row = await (await conn.execute(
            "SELECT s.id, s.tenant_id, s.source FROM scim_token s JOIN tenant t ON t.id = s.tenant_id "
            "WHERE s.token_hash = %s AND s.revoked_at IS NULL AND t.status = 'active'",
            (hash_token(tok.strip()),))).fetchone()
        if row is None:
            raise ScimError(401, "invalid token")
        await conn.execute(
            "UPDATE scim_token SET last_used_at = now() WHERE id = %s "
            "AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')", (row["id"],))
    s = settings()
    origin = s.public_api_url if s.base_path else str(request.base_url)
    base = origin.rstrip("/") + "/scim/v2"
    return Ctx(row["tenant_id"], row["source"], row["id"], base)


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        raise ScimError(400, "request body is not JSON", "invalidSyntax") from None
    if not isinstance(b, dict):
        raise ScimError(400, "request body must be an object", "invalidSyntax")
    return b


def _iso(ts: datetime) -> str:
    return ts.isoformat().replace("+00:00", "Z")


def _project(res: dict, attributes: str | None, excluded: str | None) -> dict:
    always = {"id", "schemas", "meta"}
    if attributes:
        keep = {a.strip().lower() for a in attributes.split(",") if a.strip()}
        keep = {F.norm_path(a).split(".")[0] for a in keep}
        return {k: v for k, v in res.items() if k.lower() in keep or k in always}
    if excluded:
        drop = {F.norm_path(a.strip()).split(".")[0] for a in excluded.split(",") if a.strip()}
        return {k: v for k, v in res.items() if k.lower() not in drop or k in always}
    return res


def _clean(body: dict) -> dict:
    """The stored representation: client attributes only (no id/meta/schemas/password)."""
    return {k: v for k, v in body.items() if k.lower() not in ("id", "meta", "schemas", "password")}


def _page(request: Request) -> tuple[int, int]:
    try:
        start = max(1, int(request.query_params.get("startIndex", "1")))
        count = int(request.query_params.get("count", str(MAX_COUNT)))
    except ValueError:
        raise ScimError(400, "startIndex and count must be integers", "invalidValue") from None
    return start, max(0, min(count, MAX_COUNT))


def _list(resources: list[dict], start: int, count: int) -> dict:
    page = resources[start - 1: start - 1 + count]
    return {"schemas": [LIST], "totalResults": len(resources), "startIndex": start, "itemsPerPage": len(page),
            "Resources": page}


# ------------------------------------------------------------------------------------------------ users
def user_resource(row: dict, scim_id: str, ctx: Ctx) -> dict:
    res = dict(row["attrs"] or {})
    res["active"] = row["state"] == "active"
    schemas = [USER] + ([ENTERPRISE] if any(k.lower() == ENTERPRISE.lower() for k in res) else [])
    return {"schemas": schemas, "id": scim_id, **res, "meta": {
        "resourceType": "User", "created": _iso(row["created_at"]), "lastModified": _iso(row["updated_at"]),
        "location": f"{ctx.base}/Users/{scim_id}"}}


def _user_name(res: dict) -> str:
    u = F.get_ci(res, "username")
    if not isinstance(u, str) or not u.strip() or any(c.isspace() for c in u.strip()):
        raise ScimError(400, "userName is required and may not contain whitespace", "invalidValue")
    return u.strip()


def _primary_email(res: dict) -> str | None:
    emails = F.get_ci(res, "emails")
    if not isinstance(emails, list):
        return None
    good = [e for e in emails if isinstance(e, dict) and isinstance(F.get_ci(e, "value"), str)]
    pick = next((e for e in good if P.coerce(F.get_ci(e, "primary")) is True), None) or \
        next((e for e in good if str(F.get_ci(e, "type") or "").lower() == "work"), None) or \
        (good[0] if good else None)
    return F.get_ci(pick, "value").strip().lower() if pick else None


def _display(res: dict) -> str | None:
    d = F.get_ci(res, "displayname")
    if isinstance(d, str) and d.strip():
        return d.strip()
    name = F.get_ci(res, "name")
    if isinstance(name, dict):
        f = F.get_ci(name, "formatted") or " ".join(
            x for x in (F.get_ci(name, "givenname"), F.get_ci(name, "familyname")) if isinstance(x, str))
        if f and f.strip():
            return f.strip()
    return None


async def _scim_rows(conn: AsyncConnection, ctx: Ctx, kind: str, where: str = "", params: tuple = ()) -> list[dict]:
    return await (await conn.execute(
        f"""SELECT p.*, a.external_id AS scim_id FROM principal_alias a JOIN principal p ON p.id = a.principal_id
            WHERE a.tenant_id = %s AND a.source = 'scim' AND p.kind {'= %s' if kind == 'group' else "<> %s"}
            {where} ORDER BY p.created_at, p.id""", (str(ctx.tenant_id), "group", *params))).fetchall()


async def _get_scim(conn: AsyncConnection, ctx: Ctx, kind: str, scim_id: str) -> dict:
    rows = await _scim_rows(conn, ctx, kind, "AND a.external_id = %s", (scim_id,))
    if not rows:
        raise ScimError(404, f"{'Group' if kind == 'group' else 'User'} {scim_id} not found")
    return rows[0]


async def _replace_alias(conn: AsyncConnection, ctx: Ctx, pid: int, source: str, external_id: str | None,
                         key: str | None = None) -> None:
    await conn.execute("DELETE FROM principal_alias WHERE tenant_id = %s AND principal_id = %s AND source = %s",
                       (str(ctx.tenant_id), pid, source))
    if external_id:
        other = await identity.find_alias(conn, ctx.tenant_id, source, external_id)
        if other is not None and other["id"] != pid:
            raise ScimError(409, f"externalId {external_id} is already used by another resource", "uniqueness")
        await identity.set_alias(conn, ctx.tenant_id, pid, source, external_id, key)


async def _sync_user(conn: AsyncConnection, ctx: Ctx, row: dict | None, scim_id: str, res: dict) -> int:
    """Write a User resource into the graph: key (userName), display name, attrs, state, aliases."""
    from psycopg.types.json import Jsonb

    key = identity.user_key(_user_name(res))
    active = P.coerce(F.get_ci(res, "active"))
    active = True if active is None else bool(active)
    attrs = _clean(res)
    attrs.pop(next((k for k in attrs if k.lower() == "active"), "active"), None)
    mail = _primary_email(res)
    if row is None:
        # Adopt the principal the person already has (signed in before, or named in group_membership) by
        # userName, else by primary email, unless another SCIM resource owns it.
        for k in [key] + ([f"user:{mail}"] if mail else []):
            existing = await identity.find(conn, ctx.tenant_id, k)
            if existing is None:
                continue
            if existing["kind"] == "group":
                raise ScimError(409, f"userName {key[5:]} conflicts with a group", "uniqueness")
            if not await identity.find_alias_of(conn, existing["id"], "scim"):
                row = existing
                break
        if row is None:
            if await identity.find(conn, ctx.tenant_id, key) is not None:
                raise ScimError(409, f"userName {key[5:]} is already in use", "uniqueness")
            row = {"id": await identity.ensure(conn, ctx.tenant_id, key, "user", "scim"), "key": key}
    pid = row["id"]
    if row["key"] != key:  # rename (or adoption of a principal found by email)
        other = await identity.find(conn, ctx.tenant_id, key)
        if other is not None and other["id"] != pid:
            raise ScimError(409, f"userName {key[5:]} is already in use", "uniqueness")
        await conn.execute("UPDATE principal SET key = %s WHERE id = %s", (key, pid))
    await conn.execute(
        "UPDATE principal SET kind = 'user', display_name = %s, attrs = %s, updated_at = now() WHERE id = %s",
        (_display(res), Jsonb(attrs), pid))
    await identity.set_alias(conn, ctx.tenant_id, pid, "scim", scim_id)
    ext = F.get_ci(res, "externalid")
    await _replace_alias(conn, ctx, pid, ctx.source, str(ext) if ext not in (None, "") else None)
    await _replace_alias(conn, ctx, pid, MAIL_ALIAS, scim_id if mail and f"user:{mail}" != key else None,
                         f"user:{mail}" if mail else None)
    cur = await (await conn.execute("SELECT state FROM principal WHERE id = %s", (pid,))).fetchone()
    if not active and cur["state"] == "active":
        n = await identity.deactivate_user(conn, ctx.tenant_id, pid)
        log.info("scim deactivate tenant=%s user=%s keys_revoked=%d", ctx.tenant_id, scim_id, n)
    elif active and cur["state"] != "active":
        await conn.execute("UPDATE principal SET state = 'active', updated_at = now() WHERE id = %s", (pid,))
    return pid


async def _user_out(conn: AsyncConnection, ctx: Ctx, scim_id: str) -> dict:
    return user_resource(await _get_scim(conn, ctx, "user", scim_id), scim_id, ctx)


# ------------------------------------------------------------------------------------------------ groups
def group_key(ctx: Ctx, external_id: str | None, scim_id: str) -> str:
    if external_id:
        return f"group:{ctx.source}:{external_id}"
    return f"group:scim:{scim_id}"


async def _members(conn: AsyncConnection, ctx: Ctx, group_ids: list[int]) -> dict[int, list[dict]]:
    if not group_ids:
        return {}
    rows = await (await conn.execute(
        """SELECT e.group_id, a.external_id AS value, m.kind, m.display_name, m.attrs->>'userName' AS user_name
             FROM principal_membership e JOIN principal m ON m.id = e.member_id
             JOIN principal_alias a ON a.principal_id = m.id AND a.source = 'scim'
            WHERE e.tenant_id = %s AND e.source = 'scim' AND e.group_id = ANY(%s)
            ORDER BY e.created_at""", (str(ctx.tenant_id), group_ids))).fetchall()
    out: dict[int, list[dict]] = {}
    for r in rows:
        typ = "Group" if r["kind"] == "group" else "User"
        out.setdefault(r["group_id"], []).append({
            "value": r["value"], "display": r["display_name"] or r["user_name"], "type": typ,
            "$ref": f"{ctx.base}/{typ}s/{r['value']}"})
    return out


def group_resource(row: dict, scim_id: str, ctx: Ctx, members: list[dict] | None) -> dict:
    attrs = dict(row["attrs"] or {})
    res = {"schemas": [GROUP], "id": scim_id, "displayName": row["display_name"] or attrs.get("displayName")}
    if attrs.get("externalId"):
        res["externalId"] = attrs["externalId"]
    if members is not None:
        res["members"] = members
    res["meta"] = {"resourceType": "Group", "created": _iso(row["created_at"]),
                   "lastModified": _iso(row["updated_at"]), "location": f"{ctx.base}/Groups/{scim_id}"}
    return res


async def _member_ids(conn: AsyncConnection, ctx: Ctx, values: Any) -> set[int]:
    """SCIM member references ([{value: <scim id>}] or bare ids) -> principal ids. Unknown ids are skipped:
    dropping a member narrows access, never widens it."""
    items = values if isinstance(values, list) else [values] if values is not None else []
    out: set[int] = set()
    for it in items:
        v = F.get_ci(it, "value") if isinstance(it, dict) else it
        if not isinstance(v, str) or not v:
            continue
        p = await identity.find_alias(conn, ctx.tenant_id, "scim", v)
        if p is None:
            log.warning("scim tenant=%s unknown member %s ignored", ctx.tenant_id, v)
            continue
        out.add(p["id"])
    return out


async def _group_out(conn: AsyncConnection, ctx: Ctx, scim_id: str, with_members: bool = True) -> dict:
    row = await _get_scim(conn, ctx, "group", scim_id)
    mem = (await _members(conn, ctx, [row["id"]])).get(row["id"], []) if with_members else None
    return group_resource(row, scim_id, ctx, mem)


def _wants_members(request: Request) -> bool:
    exc = (request.query_params.get("excludedAttributes") or "").lower()
    att = (request.query_params.get("attributes") or "").lower()
    if "members" in {a.strip() for a in exc.split(",")}:
        return False
    return not att or "members" in {a.strip().split(".")[0] for a in att.split(",")}


# ------------------------------------------------------------------------------------------------ routes
_SCIM_ACTIONS = {("POST", "Users"): "scim_user_created", ("PUT", "Users"): "scim_user_updated",
                 ("PATCH", "Users"): "scim_user_updated", ("DELETE", "Users"): "scim_user_deleted",
                 ("POST", "Groups"): "scim_group_created", ("PUT", "Groups"): "scim_group_updated",
                 ("PATCH", "Groups"): "scim_group_updated", ("DELETE", "Groups"): "scim_group_deleted"}


def _audit_change(request: Request, ctx: "Ctx", scim_id: str | None, resp) -> None:
    """Every successful SCIM write is an admin event (actor_kind scim, the token that made it)."""
    status = getattr(resp, "status_code", 200)
    resource = "Users" if "/Users" in request.url.path else "Groups" if "/Groups" in request.url.path else None
    action = _SCIM_ACTIONS.get((request.method, resource))
    if action is None or status >= 300:
        return
    if scim_id is None:
        try:
            scim_id = json.loads(bytes(resp.body)).get("id")
        except Exception:
            scim_id = None
    audit.log_event(ctx.tenant_id, action, actor_kind="scim", target_type="scim_" + resource.lower()[:-1],
                    target_id=scim_id, details={"source": ctx.source, "token_id": str(ctx.token_id)})


def scim_route(fn):
    """Run a handler with SCIM auth and error mapping."""
    import functools

    @functools.wraps(fn)
    async def wrapper(request: Request, *args, **kwargs):
        try:
            ctx = await _auth(request)
            resp = await fn(request, ctx, *args, **kwargs)
            _audit_change(request, ctx, kwargs.get("scim_id"), resp)
            return resp
        except ScimError as e:
            return error_response(e)
        except F.FilterError as e:
            return error_response(ScimError(400, str(e), "invalidFilter"))
        except P.PatchError as e:
            return error_response(ScimError(400, str(e), e.scim_type))
    import inspect
    sig = inspect.signature(fn)  # what FastAPI sees: the handler's parameters without the injected ctx
    wrapper.__signature__ = sig.replace(parameters=[p for n, p in sig.parameters.items() if n != "ctx"])
    return wrapper


SPC = {
    "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
    "documentationUri": "https://agentsearch.invalid/docs/scim",
    "patch": {"supported": True}, "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
    "filter": {"supported": True, "maxResults": MAX_COUNT}, "changePassword": {"supported": False},
    "sort": {"supported": False}, "etag": {"supported": False},
    "authenticationSchemes": [{"type": "oauthbearertoken", "name": "Bearer token", "primary": True,
                               "description": "Per-tenant SCIM token created by a workspace admin"}],
    "meta": {"resourceType": "ServiceProviderConfig"},
}


@router.get("/ServiceProviderConfig")
@scim_route
async def service_provider_config(request: Request, ctx: Ctx):
    return scim_response({**SPC, "meta": {**SPC["meta"], "location": f"{ctx.base}/ServiceProviderConfig"}})


@router.get("/ResourceTypes")
@scim_route
async def resource_types(request: Request, ctx: Ctx):
    rts = [{"schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"], "id": "User", "name": "User",
            "endpoint": "/Users", "schema": USER,
            "schemaExtensions": [{"schema": ENTERPRISE, "required": False}],
            "meta": {"resourceType": "ResourceType", "location": f"{ctx.base}/ResourceTypes/User"}},
           {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"], "id": "Group", "name": "Group",
            "endpoint": "/Groups", "schema": GROUP,
            "meta": {"resourceType": "ResourceType", "location": f"{ctx.base}/ResourceTypes/Group"}}]
    return scim_response(_list(rts, 1, len(rts)))


@router.get("/Schemas")
@scim_route
async def schemas(request: Request, ctx: Ctx):
    items = [{"schemas": ["urn:ietf:params:scim:schemas:core:2.0:Schema"], "id": s, "name": n,
              "meta": {"resourceType": "Schema", "location": f"{ctx.base}/Schemas/{s}"}}
             for s, n in ((USER, "User"), (GROUP, "Group"), (ENTERPRISE, "EnterpriseUser"))]
    return scim_response(_list(items, 1, len(items)))


@router.get("/Users")
@scim_route
async def list_users(request: Request, ctx: Ctx):
    start, count = _page(request)
    flt = request.query_params.get("filter")
    expr = F.parse(flt) if flt else None
    where, params = "", ()
    if expr is not None and (eq := F.simple_eq(expr)) and isinstance(eq[1], str):
        path, v = eq
        if path == "username":
            where, params = "AND p.key = %s", (identity.user_key(v),)
        elif path == "id":
            where, params = "AND a.external_id = %s", (v,)
        elif path == "externalid":
            where, params = "AND p.attrs->>'externalId' = %s", (v,)
    async with db.tenant_conn(ctx.tenant_id) as conn:
        rows = await _scim_rows(conn, ctx, "user", where, params)
    res = [user_resource(r, r["scim_id"], ctx) for r in rows]
    if expr is not None:
        res = [r for r in res if F.matches(expr, r)]
    page = _list(res, start, count)
    page["Resources"] = [_project(r, request.query_params.get("attributes"),
                                  request.query_params.get("excludedAttributes")) for r in page["Resources"]]
    return scim_response(page)


@router.post("/Users")
@scim_route
async def create_user(request: Request, ctx: Ctx):
    body = await _body(request)
    scim_id = str(uuid.uuid4())
    async with db.tenant_conn(ctx.tenant_id) as conn:
        key = identity.user_key(_user_name(body))
        existing = await identity.find(conn, ctx.tenant_id, key)
        if existing is not None and await (await conn.execute(
                "SELECT 1 FROM principal_alias WHERE principal_id = %s AND source = 'scim'",
                (existing["id"],))).fetchone():
            raise ScimError(409, f"a user with userName {key[5:]} already exists", "uniqueness")
        await _sync_user(conn, ctx, None, scim_id, body)
        out = await _user_out(conn, ctx, scim_id)
    return scim_response(out, 201, {"Location": out["meta"]["location"]})


@router.get("/Users/{scim_id}")
@scim_route
async def get_user(request: Request, ctx: Ctx, scim_id: str):
    async with db.tenant_conn(ctx.tenant_id) as conn:
        out = await _user_out(conn, ctx, scim_id)
    return scim_response(_project(out, request.query_params.get("attributes"),
                                  request.query_params.get("excludedAttributes")))


@router.put("/Users/{scim_id}")
@scim_route
async def replace_user(request: Request, ctx: Ctx, scim_id: str):
    body = await _body(request)
    async with db.tenant_conn(ctx.tenant_id) as conn:
        row = await _get_scim(conn, ctx, "user", scim_id)
        await _sync_user(conn, ctx, row, scim_id, body)
        out = await _user_out(conn, ctx, scim_id)
    return scim_response(out)


@router.patch("/Users/{scim_id}")
@scim_route
async def patch_user(request: Request, ctx: Ctx, scim_id: str):
    body = await _body(request)
    async with db.tenant_conn(ctx.tenant_id) as conn:
        row = await _get_scim(conn, ctx, "user", scim_id)
        cur = {k: v for k, v in user_resource(row, scim_id, ctx).items() if k not in ("schemas", "id", "meta")}
        new = P.apply(cur, body.get("Operations") or body.get("operations"))
        await _sync_user(conn, ctx, row, scim_id, new)
        out = await _user_out(conn, ctx, scim_id)
    return scim_response(out)


@router.delete("/Users/{scim_id}")
@scim_route
async def delete_user(request: Request, ctx: Ctx, scim_id: str):
    """Deprovision: memberships pushed by SCIM are removed, the principal is deactivated (keys and sessions
    revoked now) and the SCIM resource is gone. The principal row stays, inactive, so ACL keys never re-grant."""
    async with db.tenant_conn(ctx.tenant_id) as conn:
        row = await _get_scim(conn, ctx, "user", scim_id)
        await conn.execute("DELETE FROM principal_membership WHERE tenant_id = %s AND member_id = %s "
                           "AND source = 'scim'", (str(ctx.tenant_id), row["id"]))
        await identity.deactivate_user(conn, ctx.tenant_id, row["id"])
        await conn.execute("DELETE FROM principal_alias WHERE tenant_id = %s AND principal_id = %s "
                           "AND source = ANY(%s)", (str(ctx.tenant_id), row["id"], ["scim", ctx.source, MAIL_ALIAS]))
    return scim_response(None, 204)


@router.get("/Groups")
@scim_route
async def list_groups(request: Request, ctx: Ctx):
    start, count = _page(request)
    flt = request.query_params.get("filter")
    expr = F.parse(flt) if flt else None
    where, params = "", ()
    if expr is not None and (eq := F.simple_eq(expr)) and isinstance(eq[1], str):
        path, v = eq
        if path == "displayname":
            where, params = "AND lower(p.display_name) = lower(%s)", (v,)
        elif path == "id":
            where, params = "AND a.external_id = %s", (v,)
        elif path == "externalid":
            where, params = "AND p.attrs->>'externalId' = %s", (v,)
    need_members = _wants_members(request) or (flt is not None and "members" in flt.lower())
    async with db.tenant_conn(ctx.tenant_id) as conn:
        rows = await _scim_rows(conn, ctx, "group", where, params)
        mem = await _members(conn, ctx, [r["id"] for r in rows]) if need_members else {}
    res = [group_resource(r, r["scim_id"], ctx, mem.get(r["id"], []) if need_members else None) for r in rows]
    if expr is not None:
        res = [r for r in res if F.matches(expr, r)]
    if not _wants_members(request):
        for r in res:
            r.pop("members", None)
    page = _list(res, start, count)
    page["Resources"] = [_project(r, request.query_params.get("attributes"),
                                  request.query_params.get("excludedAttributes")) for r in page["Resources"]]
    return scim_response(page)


def _display_name(body: dict) -> str:
    d = F.get_ci(body, "displayname")
    if not isinstance(d, str) or not d.strip():
        raise ScimError(400, "displayName is required", "invalidValue")
    return d.strip()


@router.post("/Groups")
@scim_route
async def create_group(request: Request, ctx: Ctx):
    from psycopg.types.json import Jsonb

    body = await _body(request)
    name = _display_name(body)
    ext = F.get_ci(body, "externalid")
    ext = str(ext) if ext not in (None, "") else None
    scim_id = str(uuid.uuid4())
    key = group_key(ctx, ext, scim_id)
    async with db.tenant_conn(ctx.tenant_id) as conn:
        existing = await identity.find(conn, ctx.tenant_id, key)
        if existing is not None and await (await conn.execute(
                "SELECT 1 FROM principal_alias WHERE principal_id = %s AND source = 'scim'",
                (existing["id"],))).fetchone():
            raise ScimError(409, f"group {ext} already exists", "uniqueness")
        attrs = {"displayName": name, **({"externalId": ext} if ext else {})}
        gid = await identity.ensure(conn, ctx.tenant_id, key, "group", "scim", display_name=name, attrs=attrs)
        await conn.execute("UPDATE principal SET attrs = %s WHERE id = %s", (Jsonb(attrs), gid))
        await identity.set_alias(conn, ctx.tenant_id, gid, "scim", scim_id)
        if ext:
            await _replace_alias(conn, ctx, gid, ctx.source, ext)
        for m in await _member_ids(conn, ctx, F.get_ci(body, "members")):
            await identity.add_member(conn, ctx.tenant_id, gid, m, "scim")
        out = await _group_out(conn, ctx, scim_id)
    return scim_response(out, 201, {"Location": out["meta"]["location"]})


@router.get("/Groups/{scim_id}")
@scim_route
async def get_group(request: Request, ctx: Ctx, scim_id: str):
    async with db.tenant_conn(ctx.tenant_id) as conn:
        out = await _group_out(conn, ctx, scim_id, _wants_members(request))
    return scim_response(_project(out, request.query_params.get("attributes"),
                                  request.query_params.get("excludedAttributes")))


async def _update_group_attrs(conn: AsyncConnection, ctx: Ctx, row: dict, res: dict) -> None:
    from psycopg.types.json import Jsonb

    name = _display_name(res)
    ext = F.get_ci(res, "externalid")
    attrs = {"displayName": name, **({"externalId": str(ext)} if ext not in (None, "") else {})}
    await conn.execute("UPDATE principal SET display_name = %s, attrs = %s, updated_at = now() WHERE id = %s",
                       (name, Jsonb(attrs), row["id"]))
    await _replace_alias(conn, ctx, row["id"], ctx.source, attrs.get("externalId"))


@router.put("/Groups/{scim_id}")
@scim_route
async def replace_group(request: Request, ctx: Ctx, scim_id: str):
    """Replaces displayName/externalId, and the members when the body has `members` (a PUT without members
    keeps them: Okta renames groups with a members-less PUT)."""
    body = await _body(request)
    async with db.tenant_conn(ctx.tenant_id) as conn:
        row = await _get_scim(conn, ctx, "group", scim_id)
        await _update_group_attrs(conn, ctx, row, body)
        if any(k.lower() == "members" for k in body):
            await identity.replace_members(conn, ctx.tenant_id, row["id"],
                                           await _member_ids(conn, ctx, F.get_ci(body, "members")), "scim")
        out = await _group_out(conn, ctx, scim_id)
    return scim_response(out)


async def _patch_members(conn: AsyncConnection, ctx: Ctx, gid: int, op: str, flt, value: Any) -> None:
    if op == "add":
        for m in await _member_ids(conn, ctx, value):
            await identity.add_member(conn, ctx.tenant_id, gid, m, "scim")
    elif op == "replace":
        await identity.replace_members(conn, ctx.tenant_id, gid, await _member_ids(conn, ctx, value), "scim")
    elif op == "remove":
        if flt is not None:  # members[value eq "id"] (Okta, RFC)
            cur = (await _members(conn, ctx, [gid])).get(gid, [])
            drop = [m for m in cur if F.matches(flt, m)]
            ids = await _member_ids(conn, ctx, drop)
        elif value is not None:  # path "members" with a value list (Entra)
            ids = await _member_ids(conn, ctx, value)
        else:  # remove all
            ids = await identity.members(conn, ctx.tenant_id, gid, "scim")
        for m in ids:
            await identity.remove_member(conn, ctx.tenant_id, gid, m, "scim")


@router.patch("/Groups/{scim_id}")
@scim_route
async def patch_group(request: Request, ctx: Ctx, scim_id: str):
    body = await _body(request)
    ops = body.get("Operations") or body.get("operations")
    if not isinstance(ops, list) or not ops:
        raise ScimError(400, "Operations must be a non-empty list", "invalidSyntax")
    async with db.tenant_conn(ctx.tenant_id) as conn:
        row = await _get_scim(conn, ctx, "group", scim_id)
        for o in ops:
            op = str((o or {}).get("op", "")).lower()
            path, value = o.get("path"), o.get("value")
            if op not in ("add", "remove", "replace"):
                raise ScimError(400, f"unsupported op {o.get('op')!r}", "invalidSyntax")
            if path:
                try:
                    attr, flt, _ = F.parse_path(path)
                except F.FilterError as e:
                    raise ScimError(400, str(e), "invalidPath") from None
                if attr == "members":
                    await _patch_members(conn, ctx, row["id"], op, flt, value)
            elif isinstance(value, dict):
                mk = next((k for k in value if k.lower() == "members"), None)
                if mk is not None:
                    await _patch_members(conn, ctx, row["id"], op, None, value[mk])
        cur = group_resource(row, scim_id, ctx, None)
        new = P.apply({k: v for k, v in cur.items() if k not in ("schemas", "id", "meta")}, ops,
                      skip_attrs=frozenset({"members"}))
        await _update_group_attrs(conn, ctx, row, new)
    # 204: Entra's guidance (returning the member list is "not advisable"); Okta accepts 200 or 204.
    return scim_response(None, 204)


@router.delete("/Groups/{scim_id}")
@scim_route
async def delete_group(request: Request, ctx: Ctx, scim_id: str):
    async with db.tenant_conn(ctx.tenant_id) as conn:
        row = await _get_scim(conn, ctx, "group", scim_id)
        t = str(ctx.tenant_id)
        await conn.execute("DELETE FROM principal_membership WHERE tenant_id = %s AND source = 'scim' "
                           "AND (group_id = %s OR member_id = %s)", (t, row["id"], row["id"]))
        await conn.execute("DELETE FROM principal_alias WHERE tenant_id = %s AND principal_id = %s "
                           "AND source = ANY(%s)", (t, row["id"], ["scim", ctx.source]))
        others = await (await conn.execute(
            "SELECT 1 FROM principal_alias WHERE principal_id = %s UNION ALL "
            "SELECT 1 FROM principal_membership WHERE group_id = %s OR member_id = %s LIMIT 1",
            (row["id"], row["id"], row["id"]))).fetchone()
        if others is None and row["source"] == "scim":
            await conn.execute("DELETE FROM principal WHERE id = %s", (row["id"],))
    return scim_response(None, 204)


# ------------------------------------------------------------------------------------------------ tokens
class TokenIn(BaseModel):
    source: Literal["entra", "okta", "generic"] = "entra"
    label: str | None = None


def new_scim_token() -> str:
    return "scim_" + secrets.token_urlsafe(32)


async def create_token(tenant_id: UUID | str, source: str, label: str | None) -> dict:
    tok = new_scim_token()
    async with db.app_conn_no_tenant() as conn:
        row = await (await conn.execute(
            "INSERT INTO scim_token (tenant_id, token_hash, prefix, source, label) VALUES (%s, %s, %s, %s, %s) "
            "RETURNING id, created_at", (str(tenant_id), hash_token(tok), tok[:10], source, label))).fetchone()
    return {"id": row["id"], "token": tok, "prefix": tok[:10], "source": source, "label": label,
            "created_at": row["created_at"], "scim_base_path": "/scim/v2"}


@admin_router.post("", status_code=201)
async def admin_create_token(body: TokenIn, p: Principal = Depends(require_scim)):
    """Create a SCIM provisioning token. The token is shown once; only its hash is stored."""
    tok = await create_token(p.tenant_id, body.source, body.label)
    audit.log_event(p.tenant_id, "scim_token_created", actor=p, target_type="scim_token", target_id=tok["id"],
                    details={"source": body.source, "label": body.label, "prefix": tok["prefix"]})
    return tok


@admin_router.get("")
async def admin_list_tokens(p: Principal = Depends(require_scim)):
    async with db.app_conn_no_tenant() as conn:
        rows = await (await conn.execute(
            "SELECT id, prefix, source, label, created_at, last_used_at, revoked_at FROM scim_token "
            "WHERE tenant_id = %s ORDER BY created_at", (p.tenant_id,))).fetchall()
    return {"tokens": rows}


@admin_router.delete("/{token_id}", status_code=204)
async def admin_revoke_token(token_id: UUID, p: Principal = Depends(require_scim)):
    async with db.app_conn_no_tenant() as conn:
        cur = await conn.execute("UPDATE scim_token SET revoked_at = now() WHERE id = %s AND tenant_id = %s "
                                 "AND revoked_at IS NULL", (token_id, p.tenant_id))
    if cur.rowcount:
        audit.log_event(p.tenant_id, "scim_token_revoked", actor=p, target_type="scim_token", target_id=token_id)
    return Response(status_code=204)
