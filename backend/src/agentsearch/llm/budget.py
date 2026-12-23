"""Budget ledger on Postgres. tenant_conn + SELECT ... FOR UPDATE on budget rows.

Scopes: `tenant`, `user:<uuid>`; period `YYYY-MM` (UTC). A missing user row means no per-user cap; the tenant row is
materialised from tenant.monthly_budget_usd / the deployment default on first reserve.
"""
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from agentsearch import db
from agentsearch.config import settings
from agentsearch.llm.tiers import ORDER, TIERS


class BudgetExhausted(Exception):
    def __init__(self, scope: str = "", message: str = "budget exhausted", remaining_usd: float | None = None,
                 required_usd: float | None = None):
        super().__init__(message)
        self.scope = scope
        self.remaining_usd = remaining_usd
        self.required_usd = required_usd


class ReservationNotFound(Exception):
    pass


def current_period(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m")


def scopes_for(user_id: UUID | str) -> list[str]:
    return ["tenant", f"user:{user_id}"]


def _d(v: float | str | Decimal) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v))


async def reserve(run_id: UUID | str, tenant_id: UUID | str, user_id: UUID | str, tier: str,
                  period: str | None = None) -> dict[str, Any]:
    amount = _d(TIERS[tier].max_cost_usd)
    scopes = scopes_for(user_id)
    period = period or current_period()
    async with db.tenant_conn(tenant_id) as conn:
        # The deployment default is always enforced: materialise the tenant row for this period.
        await conn.execute(
            "INSERT INTO budget (tenant_id, scope, period, limit_usd) "
            "SELECT id, 'tenant', %s, COALESCE(monthly_budget_usd, %s) FROM tenant WHERE id = %s "
            "ON CONFLICT DO NOTHING",
            (period, _d(settings().default_tenant_budget_usd), tenant_id))
        # A per-user cap (service accounts) is materialised lazily each month from app_user.monthly_budget_usd.
        await conn.execute(
            "INSERT INTO budget (tenant_id, scope, period, limit_usd) "
            "SELECT tenant_id, 'user:' || id::text, %s, monthly_budget_usd FROM app_user "
            "WHERE id = %s AND monthly_budget_usd IS NOT NULL ON CONFLICT DO NOTHING", (period, user_id))
        rows = await (
            await conn.execute(
                "SELECT scope, limit_usd, reserved_usd, spent_usd FROM budget "
                "WHERE tenant_id = %s AND scope = ANY(%s) AND period = %s ORDER BY scope FOR UPDATE",
                (tenant_id, scopes, period),
            )
        ).fetchall()
        for r in rows:
            if r["spent_usd"] + r["reserved_usd"] + amount > r["limit_usd"]:
                raise BudgetExhausted(r["scope"], f"budget exhausted for scope {r['scope']}")
        if rows:
            await conn.execute(
                "UPDATE budget SET reserved_usd = reserved_usd + %s "
                "WHERE tenant_id = %s AND scope = ANY(%s) AND period = %s",
                (amount, tenant_id, [r["scope"] for r in rows], period),
            )
        res = await (
            await conn.execute(
                "INSERT INTO budget_reservation (tenant_id, run_id, user_id, period, scopes, tier, amount_usd) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (tenant_id, run_id, user_id, period, scopes, tier, amount),
            )
        ).fetchone()
    return {"reservation_id": str(res["id"]), "amount_usd": float(amount)}


async def _tenant_of(reservation_id: UUID | str) -> UUID:
    async with db.system_conn() as conn:
        row = await (
            await conn.execute("SELECT tenant_id FROM budget_reservation WHERE id = %s", (reservation_id,))
        ).fetchone()
    if row is None:
        raise ReservationNotFound(str(reservation_id))
    return row["tenant_id"]


def _view(r: dict) -> dict[str, Any]:
    return {
        "reservation_id": str(r["id"]), "run_id": str(r["run_id"]), "tenant_id": str(r["tenant_id"]),
        "user_id": str(r["user_id"]), "tier": r["tier"], "scopes": list(r["scopes"]), "period": r["period"],
        "amount_usd": float(r["amount_usd"]), "spent_usd": float(r["spent_usd"]), "status": r["status"],
    }


async def get(reservation_id: UUID | str) -> dict[str, Any]:
    tid = await _tenant_of(reservation_id)
    async with db.tenant_conn(tid) as conn:
        r = await (
            await conn.execute("SELECT * FROM budget_reservation WHERE id = %s", (reservation_id,))
        ).fetchone()
    if r is None:
        raise ReservationNotFound(str(reservation_id))
    return _view(r)


async def add_spend(reservation_id: UUID | str, tenant_id: UUID | str, cost: Decimal, model: str | None = None,
                    input_tokens: int = 0, output_tokens: int = 0) -> None:
    async with db.tenant_conn(tenant_id) as conn:
        await conn.execute(
            "UPDATE budget_reservation SET spent_usd = spent_usd + %s WHERE id = %s AND status = 'open'",
            (cost, reservation_id),
        )
        await conn.execute(
            "INSERT INTO llm_usage (tenant_id, reservation_id, run_id, period, model, input_tokens, output_tokens, "
            "cost_usd) SELECT %s, id, run_id, %s, %s, %s, %s, %s FROM budget_reservation WHERE id = %s",
            (tenant_id, current_period(), model or "unknown", input_tokens, output_tokens, cost, reservation_id),
        )


async def tokens_spent(reservation_id: UUID | str, tenant_id: UUID | str) -> int:
    """Input + output tokens metered against a reservation (all models, priced or not)."""
    async with db.tenant_conn(tenant_id) as conn:
        row = await (await conn.execute(
            "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS n FROM llm_usage WHERE reservation_id = %s",
            (reservation_id,))).fetchone()
    return int(row["n"])


async def settle(reservation_id: UUID | str, outcome: str) -> dict[str, Any]:
    """Idempotent: a reservation that is not open is returned unchanged."""
    if outcome not in ("success", "failure"):
        raise ValueError("outcome must be success|failure")
    tid = await _tenant_of(reservation_id)
    async with db.tenant_conn(tid) as conn:
        r = await (
            await conn.execute("SELECT * FROM budget_reservation WHERE id = %s FOR UPDATE", (reservation_id,))
        ).fetchone()
        if r is None:
            raise ReservationNotFound(str(reservation_id))
        if r["status"] != "open":
            return _view(r)
        ok = outcome == "success"
        charge = r["spent_usd"] if ok else Decimal(0)
        absorbed = Decimal(0) if ok else r["spent_usd"]
        await conn.execute(
            "SELECT 1 FROM budget WHERE tenant_id = %s AND scope = ANY(%s) AND period = %s "
            "ORDER BY scope FOR UPDATE",
            (tid, list(r["scopes"]), r["period"]),
        )
        await conn.execute(
            "UPDATE budget SET reserved_usd = GREATEST(reserved_usd - %s, 0), spent_usd = spent_usd + %s, "
            "absorbed_usd = absorbed_usd + %s WHERE tenant_id = %s AND scope = ANY(%s) AND period = %s",
            (r["amount_usd"], charge, absorbed, tid, list(r["scopes"]), r["period"]),
        )
        r = await (
            await conn.execute(
                "UPDATE budget_reservation SET status = %s, closed_at = now() WHERE id = %s RETURNING *",
                ("settled" if ok else "released", reservation_id),
            )
        ).fetchone()
    return _view(r)


async def usage_for(tenant_id: UUID | str, user_id: UUID | str) -> dict[str, Any]:
    scopes = scopes_for(user_id)
    period = current_period()
    async with db.tenant_conn(tenant_id) as conn:
        trow = await (await conn.execute(
            "SELECT COALESCE(monthly_budget_usd, %s) AS lim FROM tenant WHERE id = %s",
            (_d(settings().default_tenant_budget_usd), tenant_id))).fetchone()
        urow = await (await conn.execute(
            "SELECT monthly_budget_usd AS lim FROM app_user WHERE id = %s", (user_id,))).fetchone()
        rows = await (
            await conn.execute(
                "SELECT scope, limit_usd, reserved_usd, spent_usd, absorbed_usd FROM budget "
                "WHERE tenant_id = %s AND scope = ANY(%s) AND period = %s",
                (tenant_id, scopes, period),
            )
        ).fetchall()
    by = {r["scope"]: r for r in rows}
    out = []
    for s in scopes:
        r = by.get(s)
        lim = None
        if r is None and s == "tenant" and trow is not None:
            lim = trow["lim"]
        elif r is None and s != "tenant" and urow is not None and urow["lim"] is not None:
            lim = urow["lim"]  # per-user cap not yet materialised this month
        if lim is not None:
            out.append({"scope": s, "limit_usd": float(lim), "reserved_usd": 0.0, "spent_usd": 0.0,
                        "absorbed_usd": 0.0, "remaining_usd": float(lim)})
        elif r is None:
            out.append({"scope": s, "limit_usd": None, "reserved_usd": 0.0, "spent_usd": 0.0,
                        "absorbed_usd": 0.0, "remaining_usd": None})
        else:
            rem = r["limit_usd"] - r["spent_usd"] - r["reserved_usd"]
            out.append({"scope": s, "limit_usd": float(r["limit_usd"]), "reserved_usd": float(r["reserved_usd"]),
                        "spent_usd": float(r["spent_usd"]), "absorbed_usd": float(r["absorbed_usd"]),
                        "remaining_usd": float(rem)})
    eff = effective(out)
    return {"period": period, "scopes": out, "effective": eff, "affordable_tiers": affordable_tiers(eff)}


def effective(scopes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The binding scope: the limited scope with the lowest remaining budget (None when nothing is limited)."""
    limited = [s for s in scopes if s["remaining_usd"] is not None]
    if not limited:
        return None
    s = min(limited, key=lambda x: x["remaining_usd"])
    return {k: s[k] for k in ("scope", "limit_usd", "spent_usd", "reserved_usd", "remaining_usd")}


def affordable_tiers(eff: dict[str, Any] | None) -> list[str]:
    """Tiers whose max cost fits in the remaining budget (all of them when unlimited)."""
    if eff is None:
        return list(ORDER)
    return [t for t in ORDER if _d(TIERS[t].max_cost_usd) <= _d(eff["remaining_usd"])]


async def check_affordable(tenant_id: UUID | str, user_id: UUID | str, tier: str) -> None:
    """Raise BudgetExhausted (with scope/remaining/required) if the tier's max cost exceeds the binding scope."""
    u = await usage_for(tenant_id, user_id)
    eff = u["effective"]
    if eff is not None and tier not in u["affordable_tiers"]:
        raise BudgetExhausted(eff["scope"], f"budget exhausted for scope {eff['scope']}",
                              remaining_usd=eff["remaining_usd"], required_usd=TIERS[tier].max_cost_usd)
