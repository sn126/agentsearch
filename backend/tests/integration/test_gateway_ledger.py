"""Budget ledger + internal reservation endpoints (needs Postgres on 5433)."""
import asyncio
import uuid
from decimal import Decimal

import httpx
import pytest

from agentsearch import db
from agentsearch.llm import budget, client
from agentsearch.llm.gateway import create_app
from agentsearch.llm.providers import FakeProvider

pytestmark = pytest.mark.integration


async def set_budget(tid, scope, limit, **cols):
    async with db.tenant_conn(tid) as conn:
        await conn.execute(
            "INSERT INTO budget (tenant_id, scope, period, limit_usd) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (tenant_id, scope, period) DO UPDATE SET limit_usd = EXCLUDED.limit_usd",
            (tid, scope, budget.current_period(), limit))


async def row(tid, scope):
    async with db.tenant_conn(tid) as conn:
        return await (await conn.execute(
            "SELECT * FROM budget WHERE tenant_id=%s AND scope=%s AND period=%s",
            (tid, scope, budget.current_period()))).fetchone()


@pytest.fixture
def gw(monkeypatch):
    app = create_app(FakeProvider())
    client._transport = httpx.ASGITransport(app=app)
    yield app
    client._transport = None


async def test_unlimited_when_no_rows(tenant_factory, gw):
    t = await tenant_factory()
    r = await client.reserve(uuid.uuid4(), t["tenant_id"], t["user_id"], "pro")
    assert r.amount_usd == 4.0
    assert (await client.settle(r.id, "success"))["status"] == "settled"


async def test_concurrent_reserves_exactly_fit(tenant_factory, gw):
    t = await tenant_factory()
    await set_budget(t["tenant_id"], "tenant", Decimal("0.16"))  # lite = 0.05 -> fits 3
    res = await asyncio.gather(*[client.reserve(uuid.uuid4(), t["tenant_id"], t["user_id"], "lite")
                                 for _ in range(10)], return_exceptions=True)
    ok = [r for r in res if isinstance(r, client.Reservation)]
    bad = [r for r in res if isinstance(r, client.BudgetExhausted)]
    assert len(ok) == 3 and len(bad) == 7
    assert (await row(t["tenant_id"], "tenant"))["reserved_usd"] == Decimal("0.15")


async def test_user_scope_limits_and_settle_accounting(tenant_factory, gw):
    t = await tenant_factory()
    tid, uid = t["tenant_id"], t["user_id"]
    await set_budget(tid, "tenant", Decimal(10))
    await set_budget(tid, f"user:{uid}", Decimal("0.07"))
    r1 = await client.reserve(uuid.uuid4(), tid, uid, "lite")
    with pytest.raises(client.BudgetExhausted):
        await client.reserve(uuid.uuid4(), tid, uid, "lite")
    # the failed attempt must not leak a reservation in the tenant scope
    assert (await row(tid, "tenant"))["reserved_usd"] == Decimal("0.05")
    await budget.add_spend(r1.id, tid, Decimal("0.012"))
    s = await client.settle(r1.id, "success")
    assert s["status"] == "settled" and s["spent_usd"] == 0.012
    for scope in ("tenant", f"user:{uid}"):
        b = await row(tid, scope)
        assert (b["reserved_usd"], b["spent_usd"], b["absorbed_usd"]) == (0, Decimal("0.012"), 0)
    # idempotent
    await client.settle(r1.id, "success")
    await client.settle(r1.id, "failure")
    assert (await row(tid, "tenant"))["spent_usd"] == Decimal("0.012")
    # failure: charge 0, absorb
    r2 = await client.reserve(uuid.uuid4(), tid, uid, "lite")
    await budget.add_spend(r2.id, tid, Decimal("0.02"))
    s = await client.settle(r2.id, "failure")
    assert s["status"] == "released"
    b = await row(tid, "tenant")
    assert (b["reserved_usd"], b["spent_usd"], b["absorbed_usd"]) == (0, Decimal("0.012"), Decimal("0.02"))
    await client.settle(r2.id, "failure")
    assert (await row(tid, "tenant"))["absorbed_usd"] == Decimal("0.02")
    got = await client.get_reservation(r2.id)
    assert got["status"] == "released" and got["tier"] == "lite" and got["scopes"] == ["tenant", f"user:{uid}"]


async def test_internal_auth_and_unknown(tenant_factory, gw):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gw), base_url="http://gw") as c:
        r = await c.post("/internal/reservations", json={})
        assert r.status_code == 401 and r.json()["error"]["type"] == "authentication_error"
        r = await c.get(f"/internal/reservations/{uuid.uuid4()}", headers={"authorization": "Bearer dev-internal-token"})
        assert r.status_code == 404
        r = await c.get(f"/internal/reservations/{uuid.uuid4()}", headers={"x-api-key": "wrong"})
        assert r.status_code == 401


async def test_v1_budget_endpoint(tenant_factory):
    from agentsearch.api.app import create_app as api_app
    t = await tenant_factory()
    await set_budget(t["tenant_id"], "tenant", Decimal(5))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api_app()), base_url="http://api") as c:
        r = await c.get("/v1/budget", headers={"authorization": f"Bearer {t['api_key']}"})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["period"] == budget.current_period()
        by = {s["scope"]: s for s in j["scopes"]}
        assert by["tenant"]["limit_usd"] == 5.0 and by["tenant"]["remaining_usd"] == 5.0
        assert by[f"user:{t['user_id']}"]["limit_usd"] is None
        assert (await c.get("/v1/budget")).status_code == 401
