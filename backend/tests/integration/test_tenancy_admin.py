"""Tenant onboarding, admin API and self sign-up. Real Postgres, in-process app."""
import asyncio
import uuid
from decimal import Decimal

import httpx
import pytest

from agentsearch import db
from agentsearch.api.app import create_app
from agentsearch.cli import make_invite, set_budget
from agentsearch.config import settings
from agentsearch.llm import budget
from agentsearch.llm.budget import BudgetExhausted

OP = {"Authorization": "Bearer op-secret"}


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


def ws():
    return f"ws-{uuid.uuid4().hex[:10]}"


@pytest.fixture
async def http(monkeypatch):
    monkeypatch.setattr(settings(), "admin_token", "op-secret")
    monkeypatch.setattr(settings(), "signup_mode", "invite")
    monkeypatch.setattr(settings(), "default_tenant_budget_usd", 10.0)
    created: list[str] = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        c.created = created  # workspaces to delete afterwards
        yield c
    async with db.system_conn() as conn:
        for name in created:
            await conn.execute("DELETE FROM tenant WHERE name = %s", (name,))
        await conn.execute("DELETE FROM invite WHERE note = 'test-tenancy'")


async def invite(http, **kw):
    r = await http.post("/v1/operator/invites", headers=OP, json={"note": "test-tenancy", **kw})
    assert r.status_code == 201, r.text
    return r.json()


async def signup(http, code, workspace=None, email="Boss@Acme.test"):
    workspace = workspace or ws()
    r = await http.post("/v1/signup", json={"invite_code": code, "workspace": workspace, "email": email})
    if r.status_code == 201:
        http.created.append(workspace)
    return r, workspace


async def new_tenant(http):
    """Signed-up tenant: (workspace, admin api key, tenant_id)."""
    r, w = await signup(http, (await invite(http))["code"])
    assert r.status_code == 201, r.text
    return w, r.json()["api_key"], r.json()["tenant_id"]


async def add_member(http, admin_key, email="m@acme.test", **kw):
    r = await http.post("/v1/tenant/users", headers=bearer(admin_key), json={"email": email, **kw})
    assert r.status_code == 201, r.text
    return r.json()


async def count_tenants(name):
    async with db.system_conn() as conn:
        return (await (await conn.execute("SELECT count(*) AS n FROM tenant WHERE name = %s", (name,))).fetchone())["n"]


async def uses(invite_id):
    async with db.system_conn() as conn:
        return (await (await conn.execute("SELECT uses FROM invite WHERE id = %s", (invite_id,))).fetchone())["uses"]


# 1. default budget ---------------------------------------------------------------------------------------

async def test_default_budget_enforced_and_per_period(tenant_factory, monkeypatch):
    monkeypatch.setattr(settings(), "default_tenant_budget_usd", 0.06)  # lite = 0.05
    t = await tenant_factory()
    tid, uid = t["tenant_id"], t["user_id"]
    async with db.tenant_conn(tid) as conn:
        assert (await (await conn.execute("SELECT count(*) AS n FROM budget")).fetchone())["n"] == 0
    use = await budget.usage_for(tid, uid)  # effective limit visible before the first run
    assert use["scopes"][0]["limit_usd"] == pytest.approx(0.06) and use["scopes"][0]["spent_usd"] == 0
    await budget.reserve(uuid.uuid4(), tid, uid, "lite", period="2030-01")
    async with db.tenant_conn(tid) as conn:
        row = await (await conn.execute("SELECT limit_usd FROM budget WHERE scope = 'tenant' AND period = '2030-01'")
                     ).fetchone()
    assert row["limit_usd"] == Decimal("0.06")
    with pytest.raises(BudgetExhausted):
        await budget.reserve(uuid.uuid4(), tid, uid, "lite", period="2030-01")
    await budget.reserve(uuid.uuid4(), tid, uid, "lite", period="2030-02")  # fresh row, same limit
    async with db.tenant_conn(tid) as conn:
        row = await (await conn.execute("SELECT limit_usd, reserved_usd FROM budget WHERE period = '2030-02'")
                     ).fetchone()
    assert row["limit_usd"] == Decimal("0.06") and row["reserved_usd"] == Decimal("0.05")


# 2. operator budget change -------------------------------------------------------------------------------

async def test_operator_budget_change_applies_now_and_later(http, monkeypatch):
    monkeypatch.setattr(settings(), "min_tenant_budget_usd", 0.0)  # tiny budgets are the point of this test
    w, key, tid = await new_tenant(http)
    uid = (await http.get("/v1/me", headers=bearer(key))).json()["user_id"]
    await budget.reserve(uuid.uuid4(), tid, uid, "lite")
    await budget.reserve(uuid.uuid4(), tid, uid, "lite", period="2031-01")
    r = await http.patch(f"/v1/operator/tenants/{tid}", headers=OP, json={"budget_usd": 0.07})
    assert r.status_code == 200 and r.json()["effective_budget_usd"] == 0.07
    with pytest.raises(BudgetExhausted):  # 0.05 reserved + 0.05 > 0.07, immediately
        await budget.reserve(uuid.uuid4(), tid, uid, "lite")
    await budget.reserve(uuid.uuid4(), tid, uid, "lite", period="2031-02")  # new period inherits the limit
    with pytest.raises(BudgetExhausted):
        await budget.reserve(uuid.uuid4(), tid, uid, "lite", period="2031-02")
    r = await http.patch(f"/v1/operator/tenants/{tid}", headers=OP, json={"budget_usd": None})
    assert r.json()["monthly_budget_usd"] is None and r.json()["effective_budget_usd"] == 10.0
    await budget.reserve(uuid.uuid4(), tid, uid, "lite")  # default 10 again
    me = (await http.get("/v1/tenant", headers=bearer(key))).json()
    assert me["effective_budget_usd"] == 10.0 and me["workspace"] == w
    lst = [t for t in (await http.get("/v1/operator/tenants", headers=OP)).json() if t["id"] == tid][0]
    assert lst["users"] == 1 and lst["effective_budget_usd"] == 10.0


async def test_cli_budget_writes_tenant_column(tenant_factory):
    t = await tenant_factory()
    await set_budget(t["tenant"], "tenant", 3.5)
    async with db.system_conn() as conn:
        r = await (await conn.execute("SELECT monthly_budget_usd FROM tenant WHERE name = %s", (t["tenant"],))
                   ).fetchone()
    assert r["monthly_budget_usd"] == Decimal("3.5")


# 3. signup -----------------------------------------------------------------------------------------------

async def test_signup_happy_path(http):
    assert (await http.get("/v1/signup/config")).json() == {"mode": "invite", "google_sign_in": False}
    inv = await invite(http, budget_usd=2.5)
    r, w = await signup(http, inv["code"])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["workspace"] == w and body["budget_usd"] == 2.5 and body["api_key"].startswith("ask_")
    me = (await http.get("/v1/me", headers=bearer(body["api_key"]))).json()
    assert me["role"] == "admin" and me["email"] == "boss@acme.test"
    assert (await http.get("/v1/tenant", headers=bearer(body["api_key"]))).json()["effective_budget_usd"] == 2.5
    assert await uses(inv["id"]) == 1
    listed = (await http.get("/v1/operator/invites", headers=OP)).json()
    assert all("code" not in i for i in listed)


async def test_signup_invalid_invites_and_taken_workspace(http):
    inv = await invite(http)
    r, w = await signup(http, inv["code"])
    assert r.status_code == 201
    w2 = ws()
    r2, _ = await signup(http, inv["code"], w2)  # single use, now used up
    assert r2.status_code == 400 and r2.json()["error"]["code"] == "invalid_invite"
    assert await count_tenants(w2) == 0
    r3, _ = await signup(http, "inv_nonsense", ws())
    assert r3.json()["error"]["code"] == "invalid_invite"

    expired = await invite(http, expires_in_days=0.00001)
    await asyncio.sleep(1.1)
    w3 = ws()
    r4, _ = await signup(http, expired["code"], w3)
    assert r4.status_code == 400 and r4.json()["error"]["code"] == "invalid_invite" and await count_tenants(w3) == 0

    revoked = await invite(http)
    assert (await http.delete(f"/v1/operator/invites/{revoked['id']}", headers=OP)).status_code == 200
    assert (await signup(http, revoked["code"]))[0].json()["error"]["code"] == "invalid_invite"

    multi = await invite(http, max_uses=2)
    r5, _ = await signup(http, multi["code"], w)  # workspace taken
    assert r5.status_code == 409 and r5.json()["error"]["code"] == "workspace_taken"
    assert await uses(multi["id"]) == 0
    assert (await signup(http, multi["code"], "Bad Name!"))[0].status_code == 400
    assert await uses(multi["id"]) == 0


async def test_signup_closed_mode(http, monkeypatch):
    inv = await invite(http)
    monkeypatch.setattr(settings(), "signup_mode", "closed")
    assert (await http.get("/v1/signup/config")).json() == {"mode": "closed", "google_sign_in": False}
    w = ws()
    r, _ = await signup(http, inv["code"], w)
    assert r.status_code == 403 and r.json()["error"]["code"] == "signup_closed"
    assert await count_tenants(w) == 0 and await uses(inv["id"]) == 0


# 4. concurrency ------------------------------------------------------------------------------------------

async def test_racing_signups_on_single_use_invite(http):
    inv = await invite(http)
    names = [ws() for _ in range(5)]
    rs = await asyncio.gather(*[signup(http, inv["code"], n) for n in names])
    assert sorted(r.status_code for r, _ in rs) == [201, 400, 400, 400, 400]
    assert sum([await count_tenants(n) for n in names]) == 1
    assert await uses(inv["id"]) == 1


# 5. tenant admin -----------------------------------------------------------------------------------------

async def test_tenant_admin_flow(http):
    w, admin, tid = await new_tenant(http)
    m = await add_member(http, admin, "Mem@Acme.test", groups=["eng", "eng", "ops"])
    assert (await http.post("/v1/tenant/users", headers=bearer(admin), json={"email": "mem@acme.test"})
            ).json()["error"]["code"] == "user_exists"
    mk = bearer(m["api_key"])
    me = (await http.get("/v1/me", headers=mk)).json()
    assert me["role"] == "member" and {"group:eng", "group:ops"} <= set(me["principals"])
    for path in ("/v1/tenant", "/v1/tenant/users"):
        r = await http.get(path, headers=mk)
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    assert (await http.post("/v1/tenant/users", headers=mk, json={"email": "x@y.zz"})).status_code == 403
    assert (await http.delete(f"/v1/tenant/users/{m['user_id']}", headers=mk)).status_code == 403

    users = (await http.get("/v1/tenant/users", headers=bearer(admin))).json()
    assert {u["email"]: u["role"] for u in users} == {"boss@acme.test": "admin", "mem@acme.test": "member"}
    assert [u for u in users if u["email"] == "mem@acme.test"][0]["groups"] == ["eng", "ops"]

    r = await http.patch(f"/v1/tenant/users/{m['user_id']}", headers=bearer(admin), json={"groups": ["sales"]})
    assert r.status_code == 200 and r.json()["groups"] == ["sales"]
    me = (await http.get("/v1/me", headers=mk)).json()
    assert "group:sales" in me["principals"] and "group:eng" not in me["principals"]

    # promote, then the original admin may be demoted; the last admin may not
    boss = [u for u in users if u["role"] == "admin"][0]["id"]
    assert (await http.patch(f"/v1/tenant/users/{m['user_id']}", headers=bearer(admin),
                             json={"role": "admin"})).json()["role"] == "admin"
    assert (await http.patch(f"/v1/tenant/users/{boss}", headers=mk, json={"role": "member"})).status_code == 200
    r = await http.patch(f"/v1/tenant/users/{m['user_id']}", headers=mk, json={"role": "member"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "last_admin"
    r = await http.delete(f"/v1/tenant/users/{m['user_id']}", headers=mk)
    assert r.status_code == 409 and r.json()["error"]["code"] == "last_admin"

    # remove a user: key stops working at once, user and groups gone
    assert (await http.delete(f"/v1/tenant/users/{boss}", headers=mk)).status_code == 204
    assert (await http.get("/v1/me", headers=bearer(admin))).status_code == 401
    assert (await http.get("/v1/me", headers=mk)).status_code == 200
    async with db.system_conn() as conn:
        n = (await (await conn.execute("SELECT count(*) AS n FROM api_key WHERE user_id = %s", (boss,))).fetchone())
    assert n["n"] == 0


# 6. keys -------------------------------------------------------------------------------------------------

async def test_keys_create_list_revoke(http):
    _, key, _ = await new_tenant(http)
    h = bearer(key)
    r = await http.post("/v1/keys", headers=h, json={"label": "laptop"})
    assert r.status_code == 201
    new = r.json()
    assert new["api_key"].startswith("ask_") and new["prefix"] == new["api_key"][:12]
    listed = (await http.get("/v1/keys", headers=h)).json()
    assert {k["label"] for k in listed} == {"signup", "laptop"}
    assert new["api_key"] not in str(listed) and all(k["revoked_at"] is None for k in listed)
    assert (await http.get("/v1/me", headers=bearer(new["api_key"]))).status_code == 200
    assert [k for k in (await http.get("/v1/keys", headers=h)).json() if k["id"] == new["id"]][0]["last_used_at"]
    assert (await http.delete(f"/v1/keys/{new['id']}", headers=h)).status_code == 204
    assert (await http.get("/v1/me", headers=bearer(new["api_key"]))).status_code == 401
    assert [k for k in (await http.get("/v1/keys", headers=h)).json() if k["id"] == new["id"]][0]["revoked_at"]
    assert (await http.delete(f"/v1/keys/{uuid.uuid4()}", headers=h)).status_code == 404
    # revoking the key you call with is allowed
    own = [k for k in (await http.get("/v1/keys", headers=h)).json() if k["label"] == "signup"][0]
    assert (await http.delete(f"/v1/keys/{own['id']}", headers=h)).status_code == 204
    assert (await http.get("/v1/keys", headers=h)).status_code == 401


async def test_admin_manages_member_keys_member_cannot(http):
    _, admin, _ = await new_tenant(http)
    m = await add_member(http, admin)
    uid = m["user_id"]
    r = await http.post(f"/v1/keys?user_id={uid}", headers=bearer(admin), json={"label": "issued"})
    assert r.status_code == 201
    assert len((await http.get(f"/v1/keys?user_id={uid}", headers=bearer(admin))).json()) == 2
    admin_uid = (await http.get("/v1/me", headers=bearer(admin))).json()["user_id"]
    assert (await http.get(f"/v1/keys?user_id={admin_uid}", headers=bearer(m["api_key"]))).status_code == 403


# 7. suspension -------------------------------------------------------------------------------------------

async def test_suspended_tenant_keys_rejected(http):
    _, key, tid = await new_tenant(http)
    assert (await http.get("/v1/me", headers=bearer(key))).status_code == 200
    r = await http.patch(f"/v1/operator/tenants/{tid}", headers=OP, json={"status": "suspended"})
    assert r.json()["status"] == "suspended"
    assert (await http.get("/v1/me", headers=bearer(key))).status_code == 401
    await http.patch(f"/v1/operator/tenants/{tid}", headers=OP, json={"status": "active"})
    assert (await http.get("/v1/me", headers=bearer(key))).status_code == 200


# 8. operator auth ----------------------------------------------------------------------------------------

async def test_operator_auth(http, monkeypatch):
    calls = [("GET", "/v1/operator/tenants"), ("GET", "/v1/operator/invites"), ("POST", "/v1/operator/invites"),
             ("DELETE", f"/v1/operator/invites/{uuid.uuid4()}"), ("POST", "/v1/operator/tenants"),
             ("PATCH", f"/v1/operator/tenants/{uuid.uuid4()}")]
    for m, p in calls:
        for h in ({"Authorization": "Bearer wrong"}, {}):
            assert (await http.request(m, p, headers=h, json={})).status_code == 401, (m, p)
    assert (await http.get("/v1/operator/tenants", headers=OP)).status_code == 200
    r = await http.post("/v1/operator/tenants", headers=OP, json={"workspace": (w := ws()), "admin_email": "a@b.cc",
                                                                   "budget_usd": 1})
    http.created.append(w)
    assert r.status_code == 201 and (await http.get("/v1/me", headers=bearer(r.json()["api_key"]))).json()["role"] == "admin"
    monkeypatch.setattr(settings(), "admin_token", None)
    for m, p in calls:
        assert (await http.request(m, p, headers=OP, json={})).status_code == 404, (m, p)


async def test_cli_invite_works_for_signup(http):
    inv = await make_invite(1.0, 1, 1, "test-tenancy")
    r, _ = await signup(http, inv["code"])
    assert r.status_code == 201 and r.json()["budget_usd"] == 1.0


# 9. cross-tenant -----------------------------------------------------------------------------------------

async def test_cross_tenant_isolation(http):
    _, a_key, _ = await new_tenant(http)
    _, b_key, _ = await new_tenant(http)
    b_uid = (await http.get("/v1/me", headers=bearer(b_key))).json()["user_id"]
    b_key_id = (await http.get("/v1/keys", headers=bearer(b_key))).json()[0]["id"]
    a = bearer(a_key)
    assert (await http.patch(f"/v1/tenant/users/{b_uid}", headers=a, json={"role": "member"})).status_code == 404
    assert (await http.delete(f"/v1/tenant/users/{b_uid}", headers=a)).status_code == 404
    assert (await http.get(f"/v1/keys?user_id={b_uid}", headers=a)).status_code == 404
    assert (await http.post(f"/v1/keys?user_id={b_uid}", headers=a, json={})).status_code == 404
    assert (await http.delete(f"/v1/keys/{b_key_id}", headers=a)).status_code == 404
    assert (await http.delete(f"/v1/keys/{b_key_id}?user_id={b_uid}", headers=a)).status_code == 404
    users_a = (await http.get("/v1/tenant/users", headers=a)).json()
    assert b_uid not in {u["id"] for u in users_a}
    assert (await http.get("/v1/me", headers=bearer(b_key))).status_code == 200  # untouched
