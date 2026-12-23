"""Shared tenancy helpers: workspace/email validation, tenant+admin creation, keys, budgets, invites."""
import re
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation

from agentsearch.auth import hash_key, new_key
from agentsearch.config import settings

WORKSPACE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def check_workspace(name: str) -> str:
    if not (3 <= len(name) <= 40 and WORKSPACE_RE.match(name)):
        raise err(400, "invalid_workspace", "workspace must be 3-40 chars of a-z, 0-9 and '-', not starting/ending with '-'")
    return name


def check_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise err(400, "invalid_email", "invalid email address")
    return email


def check_budget(budget_usd: float | Decimal | None) -> None:
    """Invites and operator budgets have a floor (config min_tenant_budget_usd); None means the default."""
    floor = settings().min_tenant_budget_usd
    if budget_usd is not None and float(budget_usd) < floor:
        raise err(400, "budget_too_low", f"budget must be at least ${floor:g} per month")


def budget_402(e: Any) -> HTTPException:
    """402 budget_exhausted for a run the budget cannot cover. The facts are in `details` and, for convenience,
    repeated at the top level of the error object."""
    facts = {"scope": e.scope, "remaining_usd": e.remaining_usd, "required_usd": e.required_usd}
    return HTTPException(402, detail={"code": "budget_exhausted", "message": str(e), **facts, "details": facts})


def new_invite_code() -> str:
    return "inv_" + secrets.token_urlsafe(18)


def current_period() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


async def insert_key(conn: AsyncConnection, tenant_id: Any, user_id: Any, label: str | None,
                     scopes: list[str] | None = None) -> dict:
    key = new_key()
    scopes = scopes or ["*"]
    row = await (await conn.execute(
        "INSERT INTO api_key (key_hash, tenant_id, user_id, label, prefix, scopes) VALUES (%s, %s, %s, %s, %s, %s) "
        "RETURNING id", (hash_key(key), tenant_id, user_id, label, key[:12], scopes))).fetchone()
    return {"id": row["id"], "api_key": key, "prefix": key[:12], "scopes": scopes}


async def create_tenant_with_admin(conn: AsyncConnection, workspace: str, email: str, display_name: str | None,
                                   budget_usd: float | Decimal | None, key_label: str) -> dict:
    """Runs inside the caller's transaction; raises 409 workspace_taken."""
    try:
        async with conn.transaction():  # savepoint, so the caller's transaction stays usable
            t = await (await conn.execute(
                "INSERT INTO tenant (name, monthly_budget_usd) VALUES (%s, %s) RETURNING id", (workspace, budget_usd))
            ).fetchone()
    except UniqueViolation:
        raise err(409, "workspace_taken", "workspace name is already taken") from None
    u = await (await conn.execute(
        "INSERT INTO app_user (tenant_id, email, display_name, role) VALUES (%s, %s, %s, 'admin') RETURNING id",
        (t["id"], email, display_name))).fetchone()
    k = await insert_key(conn, t["id"], u["id"], key_label)
    return {"tenant_id": t["id"], "user_id": u["id"], "api_key": k["api_key"]}


async def set_tenant_budget(conn: AsyncConnection, tenant_id: Any, limit: float | Decimal | None,
                            default: float) -> None:
    """Write tenant.monthly_budget_usd and the current period's tenant row (if present). None = default."""
    await conn.execute("UPDATE tenant SET monthly_budget_usd = %s WHERE id = %s", (limit, tenant_id))
    eff = limit if limit is not None else Decimal(str(default))
    await conn.execute(
        "UPDATE budget SET limit_usd = %s WHERE tenant_id = %s AND scope = 'tenant' AND period = %s",
        (eff, tenant_id, current_period()))
