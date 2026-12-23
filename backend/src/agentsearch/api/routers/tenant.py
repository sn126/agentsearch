"""Tenant-admin API: members and workspace budget.

app_user / group_membership are protected by RLS; api_key and tenant are not, so every query on them
filters tenant_id explicitly.
"""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from psycopg import AsyncConnection
from pydantic import BaseModel

from agentsearch import audit, db
from agentsearch.api import models as m
from agentsearch.authz import require_perm
from agentsearch.config import settings
from agentsearch.llm import budget
from agentsearch.tenancy import check_email, err, insert_key
from agentsearch.types import Principal

require_users = require_perm("users.manage")
require_tenant = require_perm("tenant.manage")
router = APIRouter(prefix="/v1/tenant", tags=["tenant"],
                   responses=m.errors(401, 403, 404, 422))

Role = Literal["admin", "member", "auditor", "security_admin"]


class NewUser(BaseModel):
    email: str
    groups: list[str] = []
    role: Role = "member"


class UserPatch(BaseModel):
    groups: list[str] | None = None
    role: Role | None = None


def _groups(gs: list[str]) -> list[str]:
    return sorted({g.strip() for g in gs if g.strip()})


async def _user(conn: AsyncConnection, user_id: UUID) -> dict:
    """RLS scopes this to the caller's tenant: other tenants' ids are simply not found."""
    u = await (await conn.execute(
        "SELECT id, email, role FROM app_user WHERE id = %s AND kind = 'human' FOR UPDATE", (user_id,))).fetchone()
    if u is None:
        raise err(404, "not_found", "user not found")
    return u


async def _other_admins(conn: AsyncConnection, user_id: UUID) -> int:
    rows = await (await conn.execute(
        "SELECT id FROM app_user WHERE role = 'admin' AND kind = 'human' AND id <> %s FOR UPDATE", (user_id,))).fetchall()
    return len(rows)


@router.get("/users", response_model=list[m.UserOut])
async def list_users(p: Principal = Depends(require_users)):
    async with db.tenant_conn(p.tenant_id) as conn:
        users = await (await conn.execute(
            "SELECT id, email, display_name, role, created_at FROM app_user WHERE kind = 'human' "
            "ORDER BY created_at, email")).fetchall()
        gm = await (await conn.execute("SELECT group_name, user_email FROM group_membership")).fetchall()
        keys = await (await conn.execute(
            "SELECT user_id, count(*) AS n FROM api_key WHERE tenant_id = %s AND revoked_at IS NULL AND kind = 'key' "
            "GROUP BY user_id",
            (p.tenant_id,))).fetchall()
    kn = {k["user_id"]: k["n"] for k in keys}
    return [{"id": str(u["id"]), "email": u["email"], "display_name": u["display_name"], "role": u["role"],
             "groups": sorted(g["group_name"] for g in gm if g["user_email"] == u["email"]),
             "created_at": u["created_at"], "keys": kn.get(u["id"], 0)} for u in users]


@router.post("/users", status_code=201, response_model=m.UserCreated, responses=m.errors(400, 409))
async def add_user(b: NewUser, p: Principal = Depends(require_users)):
    email = check_email(b.email)
    async with db.tenant_conn(p.tenant_id) as conn:
        if await (await conn.execute("SELECT 1 FROM app_user WHERE email = %s", (email,))).fetchone():
            raise err(409, "user_exists", "a user with this email already exists")
        u = await (await conn.execute(
            "INSERT INTO app_user (tenant_id, email, role) VALUES (%s, %s, %s) RETURNING id",
            (p.tenant_id, email, b.role))).fetchone()
        for g in _groups(b.groups):
            await conn.execute("INSERT INTO group_membership VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                               (p.tenant_id, g, email))
        k = await insert_key(conn, p.tenant_id, u["id"], "initial")
        await audit.record(conn, p.tenant_id, "user_added", actor=p, target_type="user", target_id=u["id"],
                           details={"email": email, "role": b.role, "groups": _groups(b.groups)})
        await audit.record(conn, p.tenant_id, "key_created", actor=p, target_type="api_key", target_id=k["id"],
                           details={"user_id": str(u["id"]), "label": "initial"})
    return {"user_id": str(u["id"]), "api_key": k["api_key"]}


@router.patch("/users/{user_id}", response_model=m.UserPatched, responses=m.errors(409))
async def patch_user(user_id: UUID, b: UserPatch, p: Principal = Depends(require_users)):
    async with db.tenant_conn(p.tenant_id) as conn:
        u = await _user(conn, user_id)
        role = u["role"]
        if b.role is not None and b.role != u["role"]:
            if u["role"] == "admin" and await _other_admins(conn, user_id) == 0:
                raise err(409, "last_admin", "the last admin cannot be demoted")
            role = b.role
            await conn.execute("UPDATE app_user SET role = %s WHERE id = %s", (role, user_id))
            await audit.record(conn, p.tenant_id, "role_changed", actor=p, target_type="user", target_id=user_id,
                               details={"email": u["email"], "from": u["role"], "to": role})
        groups = None
        if b.groups is not None:
            groups = _groups(b.groups)
            await conn.execute("DELETE FROM group_membership WHERE user_email = %s", (u["email"],))
            for g in groups:
                await conn.execute("INSERT INTO group_membership VALUES (%s, %s, %s)",
                                   (p.tenant_id, g, u["email"]))
            await audit.record(conn, p.tenant_id, "groups_changed", actor=p, target_type="user", target_id=user_id,
                               details={"email": u["email"], "groups": groups})
        else:
            gs = await (await conn.execute(
                "SELECT group_name FROM group_membership WHERE user_email = %s", (u["email"],))).fetchall()
            groups = sorted(g["group_name"] for g in gs)
    return {"id": str(user_id), "email": u["email"], "role": role, "groups": groups}


@router.delete("/users/{user_id}", status_code=204, responses=m.errors(409))
async def delete_user(user_id: UUID, p: Principal = Depends(require_users)):
    async with db.tenant_conn(p.tenant_id) as conn:
        u = await _user(conn, user_id)
        if u["role"] == "admin" and await _other_admins(conn, user_id) == 0:
            raise err(409, "last_admin", "the last admin cannot be removed")
        await conn.execute("DELETE FROM api_key WHERE tenant_id = %s AND user_id = %s", (p.tenant_id, user_id))
        await conn.execute("DELETE FROM group_membership WHERE user_email = %s", (u["email"],))
        await conn.execute("DELETE FROM app_user WHERE id = %s", (user_id,))
        await audit.record(conn, p.tenant_id, "user_removed", actor=p, target_type="user", target_id=user_id,
                           details={"email": u["email"], "role": u["role"]})
    return Response(status_code=204)


@router.get("", response_model=m.TenantOut)
async def get_tenant(p: Principal = Depends(require_tenant)):
    default = settings().default_tenant_budget_usd
    async with db.tenant_conn(p.tenant_id) as conn:
        t = await (await conn.execute(
            "SELECT id, name, status, monthly_budget_usd FROM tenant WHERE id = %s", (p.tenant_id,))).fetchone()
    use = await budget.usage_for(p.tenant_id, p.user_id)
    ts = next(s for s in use["scopes"] if s["scope"] == "tenant")
    m = t["monthly_budget_usd"]
    return {"tenant_id": str(t["id"]), "workspace": t["name"], "status": t["status"],
            "monthly_budget_usd": float(m) if m is not None else None,
            "effective_budget_usd": float(m) if m is not None else default,
            "period": use["period"], "spent_usd": ts["spent_usd"], "reserved_usd": ts["reserved_usd"]}
