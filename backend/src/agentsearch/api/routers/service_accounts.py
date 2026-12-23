"""Service accounts: non-human principals for agents and integrations.

A service account is an `app_user` with kind='service', never an admin, with a handle `name@service.<workspace>`.
Its keys carry scopes (checked on every route, see auth.require_scope), it can have its own monthly budget (the
`user:<id>` scope) and it cannot call /v1/tenant/* or manage keys. Rotation: create a new key here, switch the
caller over, then revoke the old one with DELETE /v1/keys/{key_id}?user_id=<account id> (admin).
"""
import re
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from psycopg import AsyncConnection
from pydantic import BaseModel, Field

from agentsearch import audit, db
from agentsearch.api import models as m
from agentsearch.api.routers.tenant import _groups
from agentsearch.authz import require_perm
from agentsearch.tenancy import current_period, err, insert_key
from agentsearch.types import Principal

require_users = require_perm("users.manage")
router = APIRouter(prefix="/v1/tenant/service-accounts", tags=["service accounts"],
                   dependencies=[Depends(require_users)], responses=m.errors(401, 403, 404, 422))

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,38}[a-z0-9]$")
DEFAULT_SCOPES: list[m.Scope] = ["search", "extract"]
UNLIMITED = 999_999  # stand-in limit when a cap is removed while a run still holds a reservation


class NewServiceAccount(BaseModel):
    name: str = Field(description="2-40 chars of a-z, 0-9, '.', '_' and '-'")
    groups: list[str] = []
    scopes: list[m.Scope] = Field(default_factory=lambda: list(DEFAULT_SCOPES), min_length=1)
    monthly_budget_usd: float | None = Field(default=None, ge=0, description="null: only the workspace budget")
    display_name: str | None = None


class ServiceAccountPatch(BaseModel):
    groups: list[str] | None = None
    scopes: list[m.Scope] | None = Field(default=None, min_length=1, description="applies to keys created afterwards")
    monthly_budget_usd: float | None = Field(default=None, ge=0, description="null removes the cap")
    display_name: str | None = None


class NewServiceKey(BaseModel):
    label: str | None = None


def _scopes(xs: list[str]) -> list[str]:
    return sorted(set(xs))


async def _account(conn: AsyncConnection, account_id: UUID, lock: bool = False) -> dict:
    """RLS scopes this to the caller's tenant."""
    row = await (await conn.execute(
        "SELECT id, email, display_name, scopes, monthly_budget_usd, created_at FROM app_user "
        "WHERE id = %s AND kind = 'service'" + (" FOR UPDATE" if lock else ""), (account_id,))).fetchone()
    if row is None:
        raise err(404, "not_found", "service account not found")
    return row


async def _views(conn: AsyncConnection, tenant_id: UUID, accounts: list[dict]) -> list[dict]:
    if not accounts:
        return []
    ids = [a["id"] for a in accounts]
    emails = [a["email"] for a in accounts]
    month = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    keys = await (await conn.execute(
        "SELECT id, user_id, prefix, label, scopes, created_at, last_used_at, revoked_at FROM api_key "
        "WHERE tenant_id = %s AND user_id = ANY(%s) ORDER BY created_at DESC", (tenant_id, ids))).fetchall()
    gm = await (await conn.execute(
        "SELECT user_email, group_name FROM group_membership WHERE user_email = ANY(%s)", (emails,))).fetchall()
    spend = {r["user_id"]: r["usd"] for r in await (await conn.execute(
        "SELECT user_id, COALESCE(sum(cost_usd), 0) AS usd FROM run WHERE tenant_id = %s AND user_id = ANY(%s) "
        "AND created_at >= %s GROUP BY user_id", (tenant_id, ids, month))).fetchall()}
    out = []
    for a in accounts:
        ks = [k for k in keys if k["user_id"] == a["id"]]
        used = [k["last_used_at"] for k in ks if k["last_used_at"]]
        email = a["email"]
        out.append({
            "id": a["id"], "name": email.split("@", 1)[0], "email": email, "display_name": a["display_name"],
            "groups": sorted(g["group_name"] for g in gm if g["user_email"] == email),
            "scopes": list(a["scopes"]),
            "monthly_budget_usd": float(a["monthly_budget_usd"]) if a["monthly_budget_usd"] is not None else None,
            "spent_usd_this_month": float(spend.get(a["id"], 0)), "created_at": a["created_at"],
            "last_used_at": max(used) if used else None, "keys": ks})
    return out


async def _set_user_budget(conn: AsyncConnection, tenant_id: UUID, user_id: UUID, limit: float | None) -> None:
    """Store the cap and bring the current month's ledger row in line (later months are created lazily)."""
    await conn.execute("UPDATE app_user SET monthly_budget_usd = %s WHERE id = %s", (limit, user_id))
    scope, period = f"user:{user_id}", current_period()
    if limit is not None:
        await conn.execute(
            "INSERT INTO budget (tenant_id, scope, period, limit_usd) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (tenant_id, scope, period) DO UPDATE SET limit_usd = EXCLUDED.limit_usd",
            (tenant_id, scope, period, limit))
        return
    gone = await conn.execute(
        "DELETE FROM budget WHERE tenant_id = %s AND scope = %s AND period = %s AND reserved_usd = 0",
        (tenant_id, scope, period))
    if gone.rowcount == 0:  # a run holds a reservation: keep the row, lift the limit
        await conn.execute("UPDATE budget SET limit_usd = %s WHERE tenant_id = %s AND scope = %s AND period = %s",
                           (UNLIMITED, tenant_id, scope, period))


async def _set_groups(conn: AsyncConnection, tenant_id: UUID, email: str, groups: list[str]) -> None:
    await conn.execute("DELETE FROM group_membership WHERE user_email = %s", (email,))
    for g in _groups(groups):
        await conn.execute("INSERT INTO group_membership VALUES (%s, %s, %s)", (tenant_id, g, email))


@router.get("", response_model=list[m.ServiceAccountOut])
async def list_service_accounts(p: Principal = Depends(require_users)):
    async with db.tenant_conn(p.tenant_id) as conn:
        accounts = await (await conn.execute(
            "SELECT id, email, display_name, scopes, monthly_budget_usd, created_at FROM app_user "
            "WHERE kind = 'service' ORDER BY created_at, email")).fetchall()
        return await _views(conn, p.tenant_id, accounts)


@router.post("", status_code=201, response_model=m.ServiceAccountCreated, responses=m.errors(400, 409))
async def create_service_account(b: NewServiceAccount, p: Principal = Depends(require_users)):
    name = b.name.strip().lower()
    if not NAME_RE.match(name):
        raise err(400, "invalid_name", "name must be 2-40 chars of a-z, 0-9, '.', '_' and '-'")
    scopes = _scopes(b.scopes)
    async with db.tenant_conn(p.tenant_id) as conn:
        ws = (await (await conn.execute("SELECT name FROM tenant WHERE id = %s", (p.tenant_id,))).fetchone())["name"]
        email = f"{name}@service.{ws}"
        if await (await conn.execute("SELECT 1 FROM app_user WHERE email = %s", (email,))).fetchone():
            raise err(409, "user_exists", "a service account with this name already exists")
        u = await (await conn.execute(
            "INSERT INTO app_user (tenant_id, email, display_name, role, kind, scopes) "
            "VALUES (%s, %s, %s, 'member', 'service', %s) RETURNING id",
            (p.tenant_id, email, b.display_name or name, scopes))).fetchone()
        await _set_groups(conn, p.tenant_id, email, b.groups)
        if b.monthly_budget_usd is not None:
            await _set_user_budget(conn, p.tenant_id, u["id"], b.monthly_budget_usd)
        k = await insert_key(conn, p.tenant_id, u["id"], "initial", scopes)
        await audit.record(conn, p.tenant_id, "service_account_created", actor=p, target_type="user",
                           target_id=u["id"], details={"email": email, "scopes": scopes, "key_id": str(k["id"])})
    return {"user_id": str(u["id"]), "email": email, "key_id": str(k["id"]), "api_key": k["api_key"],
            "scopes": scopes}


@router.patch("/{account_id}", response_model=m.ServiceAccountOut)
async def patch_service_account(account_id: UUID, b: ServiceAccountPatch, p: Principal = Depends(require_users)):
    async with db.tenant_conn(p.tenant_id) as conn:
        a = await _account(conn, account_id, lock=True)
        if b.groups is not None:
            await _set_groups(conn, p.tenant_id, a["email"], b.groups)
        if b.scopes is not None:
            await conn.execute("UPDATE app_user SET scopes = %s WHERE id = %s", (_scopes(b.scopes), account_id))
        if b.display_name is not None:
            await conn.execute("UPDATE app_user SET display_name = %s WHERE id = %s", (b.display_name, account_id))
        if "monthly_budget_usd" in b.model_fields_set:
            await _set_user_budget(conn, p.tenant_id, account_id, b.monthly_budget_usd)
        a = await _account(conn, account_id)
        await audit.record(conn, p.tenant_id, "service_account_updated", actor=p, target_type="user",
                           target_id=account_id, details={"changed": sorted(b.model_fields_set)})
        return (await _views(conn, p.tenant_id, [a]))[0]


@router.delete("/{account_id}", status_code=204)
async def delete_service_account(account_id: UUID, p: Principal = Depends(require_users)):
    """Deletes the account and all its keys in one transaction: the keys stop working at once."""
    async with db.tenant_conn(p.tenant_id) as conn:
        a = await _account(conn, account_id, lock=True)
        await conn.execute("DELETE FROM api_key WHERE tenant_id = %s AND user_id = %s", (p.tenant_id, account_id))
        await conn.execute("DELETE FROM group_membership WHERE user_email = %s", (a["email"],))
        await conn.execute("DELETE FROM app_user WHERE id = %s", (account_id,))
        await audit.record(conn, p.tenant_id, "service_account_deleted", actor=p, target_type="user",
                           target_id=account_id, details={"email": a["email"]})
    return Response(status_code=204)


@router.post("/{account_id}/keys", status_code=201, response_model=m.ServiceKeyCreated)
async def create_service_key(account_id: UUID, b: NewServiceKey | None = None,
                             p: Principal = Depends(require_users)):
    """A new key with the account's current scopes. Existing keys keep working until revoked
    (DELETE /v1/keys/{key_id}?user_id=<account id>), which makes rotation zero-downtime."""
    async with db.tenant_conn(p.tenant_id) as conn:
        a = await _account(conn, account_id)
        k = await insert_key(conn, p.tenant_id, account_id, (b.label if b else None) or "rotated", list(a["scopes"]))
        await audit.record(conn, p.tenant_id, "key_created", actor=p, target_type="api_key", target_id=k["id"],
                           details={"user_id": str(account_id), "label": (b.label if b else None) or "rotated"})
    return {"id": str(k["id"]), "user_id": str(account_id), "api_key": k["api_key"], "prefix": k["prefix"],
            "scopes": k["scopes"]}
