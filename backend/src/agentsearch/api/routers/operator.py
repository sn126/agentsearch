"""Operator API: invites and tenants. Bearer AS_ADMIN_TOKEN."""
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from agentsearch import audit, db
from agentsearch.api import models as m
from agentsearch.auth import hash_key, require_operator
from agentsearch.config import settings
from agentsearch.tenancy import (
    check_budget,
    check_email,
    check_workspace,
    create_tenant_with_admin,
    current_period,
    err,
    new_invite_code,
    set_tenant_budget,
)

router = APIRouter(prefix="/v1/operator", tags=["operator"], dependencies=[Depends(require_operator)],
                   responses=m.errors(401, 404, 422))


class InviteBody(BaseModel):
    note: str | None = None
    budget_usd: float | None = Field(default=None, ge=0)
    max_uses: int = Field(default=1, ge=1)
    expires_in_days: float | None = Field(default=14, gt=0)


@router.post("/invites", status_code=201, response_model=m.InviteCreated, responses=m.errors(400))
async def create_invite(b: InviteBody):
    check_budget(b.budget_usd)
    code = new_invite_code()
    exp = datetime.now(UTC) + timedelta(days=b.expires_in_days) if b.expires_in_days else None
    async with db.system_conn() as conn:
        r = await (await conn.execute(
            "INSERT INTO invite (code_hash, prefix, note, budget_usd, max_uses, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id", (hash_key(code), code[:8], b.note, b.budget_usd,
                                                              b.max_uses, exp))).fetchone()
    return {"id": str(r["id"]), "code": code, "prefix": code[:8], "max_uses": b.max_uses,
            "expires_at": exp, "budget_usd": b.budget_usd}


@router.get("/invites", response_model=list[m.InviteOut])
async def list_invites():
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT id, prefix, note, budget_usd, max_uses, uses, expires_at, created_at, revoked_at "
            "FROM invite ORDER BY created_at DESC")).fetchall()
    return [{**r, "id": str(r["id"]), "budget_usd": float(r["budget_usd"]) if r["budget_usd"] is not None else None}
            for r in rows]


@router.delete("/invites/{invite_id}", response_model=m.InviteRevoked)
async def revoke_invite(invite_id: UUID):
    async with db.system_conn() as conn:
        r = await (await conn.execute(
            "UPDATE invite SET revoked_at = COALESCE(revoked_at, now()) WHERE id = %s RETURNING id",
            (invite_id,))).fetchone()
    if r is None:
        raise err(404, "not_found", "invite not found")
    return {"id": str(r["id"]), "revoked": True}


class TenantBody(BaseModel):
    workspace: str
    admin_email: str
    budget_usd: float | None = Field(default=None, ge=0)


@router.post("/tenants", status_code=201, response_model=m.OperatorTenantCreated, responses=m.errors(400, 409))
async def create_tenant(b: TenantBody):
    check_budget(b.budget_usd)
    workspace, email = check_workspace(b.workspace), check_email(b.admin_email)
    async with db.system_conn() as conn:
        out = await create_tenant_with_admin(conn, workspace, email, None, b.budget_usd, "operator")
    return {"tenant_id": str(out["tenant_id"]), "user_id": str(out["user_id"]), "api_key": out["api_key"]}


def _month_bounds(period: str) -> tuple[datetime, datetime]:
    y, mo = int(period[:4]), int(period[5:7])
    start = datetime(y, mo, 1, tzinfo=UTC)
    return start, datetime(y + (mo == 12), mo % 12 + 1, 1, tzinfo=UTC)


@router.get("/tenants", response_model=list[m.OperatorTenant])
async def list_tenants():
    """Spend is the sum of run costs this UTC month; `budget_spent_usd` is the ledger, for comparison."""
    default = settings().default_tenant_budget_usd
    period = current_period()
    lo, hi = _month_bounds(period)
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT t.id, t.name, t.status, t.created_at, t.monthly_budget_usd, t.allowed_file_roots,
                      (SELECT count(*) FROM app_user u WHERE u.tenant_id = t.id) AS users,
                      COALESCE((SELECT b.spent_usd FROM budget b WHERE b.tenant_id = t.id AND b.scope = 'tenant'
                                AND b.period = %s), 0) AS ledger,
                      COALESCE((SELECT sum(r.cost_usd) FROM run r WHERE r.tenant_id = t.id
                                AND r.created_at >= %s AND r.created_at < %s), 0) AS spent
               FROM tenant t ORDER BY t.created_at DESC""", (period, lo, hi))).fetchall()
    return [{"id": str(r["id"]), "workspace": r["name"], "status": r["status"], "created_at": r["created_at"],
             "users": r["users"],
             "monthly_budget_usd": float(r["monthly_budget_usd"]) if r["monthly_budget_usd"] is not None else None,
             "effective_budget_usd": float(r["monthly_budget_usd"]) if r["monthly_budget_usd"] is not None else default,
             "spent_usd_this_month": float(r["spent"]), "budget_spent_usd": float(r["ledger"]),
             "allowed_file_roots": list(r["allowed_file_roots"])} for r in rows]


@router.get("/usage", response_model=m.OperatorUsage, responses=m.errors(400))
async def usage(period: str | None = None):
    """Spend per tenant (sum of run costs in the UTC month) and per model (from the gateway's usage rows)."""
    period = period or current_period()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        raise err(400, "invalid_period", "period must be YYYY-MM")
    lo, hi = _month_bounds(period)
    async with db.system_conn() as conn:
        ts = await (await conn.execute(
            """SELECT t.id, t.name, COALESCE(sum(r.cost_usd), 0) AS spent, count(r.id) AS runs
               FROM tenant t LEFT JOIN run r ON r.tenant_id = t.id AND r.created_at >= %s AND r.created_at < %s
               GROUP BY t.id, t.name ORDER BY spent DESC, t.name""", (lo, hi))).fetchall()
        ms = await (await conn.execute(
            """SELECT model, sum(cost_usd) AS usd, sum(input_tokens) AS i, sum(output_tokens) AS o
               FROM llm_usage WHERE period = %s GROUP BY model ORDER BY usd DESC""", (period,))).fetchall()
    tenants = [{"id": str(r["id"]), "workspace": r["name"], "spent_usd": float(r["spent"]), "runs": r["runs"]}
               for r in ts]
    return {"period": period, "total_usd": round(sum(t["spent_usd"] for t in tenants), 6), "tenants": tenants,
            "by_model": [{"model": r["model"], "usd": float(r["usd"]), "input_tokens": int(r["i"]),
                          "output_tokens": int(r["o"])} for r in ms]}


class TenantPatch(BaseModel):
    budget_usd: float | None = Field(default=None, ge=0)
    status: Literal["active", "suspended"] | None = None
    allowed_file_roots: list[str] | None = Field(
        default=None, description="absolute directories files connectors may read (replaces the list)")


def _check_roots(roots: list[str]) -> list[str]:
    out: list[str] = []
    for r in roots:
        p = Path(r)
        try:
            real = p.resolve(strict=True) if p.is_absolute() else None
        except (OSError, ValueError, RuntimeError):
            real = None
        if real is None or not real.is_dir():
            raise err(400, "invalid_root", f"{r!r} must be an absolute path to an existing directory")
        if real == Path(real.anchor):
            raise err(400, "invalid_root", "the filesystem root cannot be approved")
        if str(real) not in out:
            out.append(str(real))
    return out


@router.patch("/tenants/{tenant_id}", response_model=m.OperatorTenantPatched, responses=m.errors(400))
async def patch_tenant(tenant_id: UUID, b: TenantPatch):
    if "budget_usd" in b.model_fields_set:
        check_budget(b.budget_usd)
    roots = _check_roots(b.allowed_file_roots) if b.allowed_file_roots is not None else None
    async with db.system_conn() as conn:
        t = await (await conn.execute("SELECT id FROM tenant WHERE id = %s FOR UPDATE", (tenant_id,))).fetchone()
        if t is None:
            raise err(404, "not_found", "tenant not found")
        if "budget_usd" in b.model_fields_set:
            await set_tenant_budget(conn, tenant_id, b.budget_usd, settings().default_tenant_budget_usd)
        if b.status is not None:
            await conn.execute("UPDATE tenant SET status = %s WHERE id = %s", (b.status, tenant_id))
        if roots is not None:
            await conn.execute("UPDATE tenant SET allowed_file_roots = %s WHERE id = %s", (roots, tenant_id))
        changed = sorted(b.model_fields_set)
        if changed:
            await audit.record(conn, tenant_id, "tenant_status_changed", actor_kind="operator", target_type="tenant",
                               target_id=tenant_id, details={"changed": changed, "status": b.status,
                                                             "budget_usd": b.budget_usd,
                                                             "allowed_file_roots": roots})
        r = await (await conn.execute(
            "SELECT id, name, status, monthly_budget_usd, allowed_file_roots FROM tenant WHERE id = %s",
            (tenant_id,))).fetchone()
    mb = r["monthly_budget_usd"]
    return {"id": str(r["id"]), "workspace": r["name"], "status": r["status"],
            "monthly_budget_usd": float(mb) if mb is not None else None,
            "effective_budget_usd": float(mb) if mb is not None else settings().default_tenant_budget_usd,
            "allowed_file_roots": list(r["allowed_file_roots"])}


@router.get("/status", response_model=m.OperatorStatus)
async def status():
    """Firing alerts plus live component checks (each bounded to a few seconds; a failing check never fails this)."""
    import asyncio

    from agentsearch import alerts
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT key, rule, severity, message, details, first_fired_at, last_seen_at FROM alert_state "
            "WHERE firing ORDER BY first_fired_at, key")).fetchall()
        last = await (await conn.execute("SELECT max(last_seen_at) AS at FROM alert_state")).fetchone()
    tei = alerts.tei_servers()
    results = await asyncio.gather(alerts.check_postgres(), alerts.check_opensearch(), alerts.check_valkey(),
                                   alerts.check_tasks(), *(alerts.check_tei(u) for u in tei.values()),
                                   alerts.check_projector_lag())
    names = ["postgres", "opensearch", "valkey", "tasks", *tei, "projector_lag_seconds"]
    return {"alerts": [dict(r) for r in rows], "components": dict(zip(names, results)),
            "last_evaluated_at": last["at"]}


class RevokeKeysBody(BaseModel):
    kinds: list[Literal["key", "session"]] = Field(default_factory=lambda: ["key", "session"])
    user_id: UUID | None = None
    prefix: str | None = None


@router.post("/tenants/{tenant_id}/revoke-keys", response_model=m.KeysRevoked)
async def revoke_tenant_keys(tenant_id: UUID, b: RevokeKeysBody):
    """Revoke every unrevoked API key / session of a tenant (optionally one user's, or one key prefix)."""
    sql = "UPDATE api_key SET revoked_at = now() WHERE tenant_id = %s AND revoked_at IS NULL AND kind = ANY(%s)"
    args: list = [tenant_id, list(b.kinds)]
    if b.user_id is not None:
        sql += " AND user_id = %s"
        args.append(b.user_id)
    if b.prefix:
        sql += " AND prefix = %s"
        args.append(b.prefix)
    async with db.system_conn() as conn:
        if await (await conn.execute("SELECT 1 FROM tenant WHERE id = %s", (tenant_id,))).fetchone() is None:
            raise err(404, "not_found", "tenant not found")
        n = (await conn.execute(sql, args)).rowcount
        await audit.record(conn, tenant_id, "key_revoked", actor_kind="operator", target_type="tenant",
                           target_id=tenant_id, details={"bulk": True, "kinds": list(b.kinds), "revoked": n,
                                                         "user_id": str(b.user_id) if b.user_id else None,
                                                         "prefix": b.prefix})
    return {"tenant_id": str(tenant_id), "revoked": n}
