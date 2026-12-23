"""Connector security and lifecycle, budget visibility, operator spend, API contract."""
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from support import allow_file_roots, sync, wait_task, workers

from agentsearch import db
from agentsearch.api.app import create_app
from agentsearch.cli import bootstrap, set_budget
from agentsearch.config import settings
from agentsearch.llm import budget
from agentsearch.tasks import schedules
from agentsearch.workflows import connector_sync as cs

pytestmark = pytest.mark.integration
OP = {"Authorization": "Bearer op-secret"}


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
async def http(monkeypatch, tmp_path):
    monkeypatch.setattr(settings(), "admin_token", "op-secret")
    monkeypatch.setattr(settings(), "files_base_dir", tmp_path / "sources")
    created: list[str] = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        c.created = created
        yield c
    async with db.system_conn() as conn:
        for name in created:
            await conn.execute("DELETE FROM tenant WHERE name = %s", (name,))


@pytest.fixture
async def world(http, tenant_factory):
    """A tenant with an admin and a member."""
    admin = await tenant_factory("boss@acme.test", [])
    member = await bootstrap(admin["tenant"], "emp@acme.test", [])
    return {"admin": bearer(admin["api_key"]), "member": bearer(member["api_key"]), "tid": admin["tenant_id"],
            "workspace": admin["tenant"], "http": http}


# ------------------------------------------------------------------ item 1: connector security


async def test_members_cannot_write_connectors_but_can_read(world, tmp_path):
    http, a, m = world["http"], world["admin"], world["member"]
    d = tmp_path / "sources" / world["workspace"]
    d.mkdir(parents=True)
    r = await http.post("/v1/connectors", headers=a, json={"kind": "files", "name": "n", "config": {"root": str(d)},
                                                           "schedule_cron": ""})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    body = {"kind": "files", "name": "x", "config": {"root": str(d)}}
    for resp in (await http.post("/v1/connectors", headers=m, json=body),
                 await http.patch(f"/v1/connectors/{cid}", headers=m, json={"name": "y"}),
                 await http.delete(f"/v1/connectors/{cid}", headers=m),
                 await http.post(f"/v1/connectors/{cid}/sync", headers=m)):
        assert resp.status_code == 403 and resp.json()["error"]["code"] == "forbidden"
    assert [c["id"] for c in (await http.get("/v1/connectors", headers=m)).json()["connectors"]] == [cid]
    assert (await http.get(f"/v1/connectors/{cid}/runs", headers=m)).status_code == 200


async def test_root_validation_at_the_api(world, tmp_path):
    http, a = world["http"], world["admin"]
    base = tmp_path / "sources"
    mine = base / world["workspace"]
    mine.mkdir(parents=True)
    (mine / "team").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "other").mkdir()
    (mine / "evil").symlink_to(outside, target_is_directory=True)

    async def create(root, **kw):
        return await http.post("/v1/connectors", headers=a, json={"kind": "files", "name": "n",
                                                                  "config": {"root": str(root)}, **kw})

    for bad in (outside, base / "other", mine / ".." / "other", mine / "evil", "relative", "/nonexistent"):
        r = await create(bad)
        assert r.status_code == 400 and r.json()["error"]["code"] == "root_not_allowed", (bad, r.text)
    r = await create(mine / "team")  # allowed: under the workspace directory
    assert r.status_code == 201, r.text
    assert r.json()["config"]["root"] == str((mine / "team").resolve())
    # the operator approves the outside directory: now it works
    await allow_file_roots(world["tid"], outside)
    assert (await create(outside, schedule_cron="")).status_code == 201
    # PATCH re-validates the root as well
    cid = r.json()["id"]
    r = await http.patch(f"/v1/connectors/{cid}", headers=a, json={"config": {"root": str(base / "other")}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "root_not_allowed"
    for c in (await http.get("/v1/connectors", headers=a)).json()["connectors"]:
        if c["schedule_cron"]:
            await cs.set_schedule(world["tid"], c["id"], None)


async def test_first_use_creates_the_workspace_dir_and_list_reports_it(world, tmp_path):
    http, a = world["http"], world["admin"]
    d = tmp_path / "sources" / world["workspace"]
    assert not d.exists()
    r = await http.post("/v1/connectors", headers=a, json={"kind": "files", "name": "n", "config": {"root": str(d)},
                                                           "schedule_cron": ""})
    assert r.status_code == 201 and d.is_dir()
    files = (await http.get("/v1/connectors", headers=a)).json()["files"]
    assert files == {"default_dir": str(d), "allowed_roots": []}


async def test_sync_rechecks_the_root_in_the_worker(world, tmp_path, exclusive_infra):
    http, a = world["http"], world["admin"]
    d = tmp_path / "sources" / world["workspace"]
    d.mkdir(parents=True)
    (d / "x.md").write_text("# X\nhello")
    cid = (await http.post("/v1/connectors", headers=a, json={"kind": "files", "name": "n",
                                                              "config": {"root": str(d)}, "schedule_cron": ""})).json()["id"]
    async with workers():
        res = await sync(world["tid"], cid)  # approved: completes
        assert res["status"] == "completed" and res["upserted"] == 1
        # the operator moves the base dir: the stored root is no longer allowed, so the sync fails
        settings().files_base_dir = tmp_path / "elsewhere"
        r = await http.post(f"/v1/connectors/{cid}/sync", headers=a)
        assert r.status_code == 202
        await wait_task(r.json()["workflow_id"])
        lr = (await http.get("/v1/connectors", headers=a)).json()["connectors"][0]["last_run"]
        assert lr["status"] == "failed" and lr["errors"] == 1 and lr["error"].startswith("root_not_allowed")
        # data is kept
        async with db.tenant_conn(world["tid"]) as conn:
            n = (await (await conn.execute("SELECT count(*) AS n FROM document WHERE NOT deleted")).fetchone())["n"]
        assert n == 1


# ------------------------------------------------------------------ item 5: connectors


async def test_default_schedule_patch_pause_and_delete(world, tmp_path, exclusive_infra):
    http, a = world["http"], world["admin"]
    d = tmp_path / "sources" / world["workspace"]
    d.mkdir(parents=True)
    (d / "x.md").write_text("# X\nhello")
    r = await http.post("/v1/connectors", headers=a, json={"kind": "files", "name": "n", "config": {"root": str(d)}})
    assert r.status_code == 201
    cid = r.json()["id"]
    assert r.json()["schedule_cron"] == "*/15 * * * *" and r.json()["paused"] is False
    async def sched():
        async with db.tenant_conn(world["tid"]) as conn:
            return await schedules.get(conn, cs.schedule_id_for(cid))

    assert (await sched())["paused"] is False and (await sched())["cron"] == "*/15 * * * *"
    listed = (await http.get("/v1/connectors", headers=a)).json()["connectors"][0]
    assert listed["last_run"] is None and listed["next_run_at"] is not None
    manual = (await http.post("/v1/connectors", headers=a, json={"kind": "files", "name": "m",
                                                                 "config": {"root": str(d)}, "schedule_cron": ""})).json()
    assert manual["schedule_cron"] is None
    # PATCH: rename, pause, new cron
    r = await http.patch(f"/v1/connectors/{cid}", headers=a, json={"name": "renamed", "paused": True})
    assert r.status_code == 200 and r.json()["name"] == "renamed" and r.json()["paused"] is True
    assert r.json()["next_run_at"] is None
    assert (await sched())["paused"] is True
    r = await http.patch(f"/v1/connectors/{cid}", headers=a, json={"paused": False, "schedule_cron": "0 * * * *"})
    assert r.json()["schedule_cron"] == "0 * * * *" and r.json()["next_run_at"] is not None
    assert (await sched())["paused"] is False and (await sched())["cron"] == "0 * * * *"
    r = await http.patch(f"/v1/connectors/{cid}", headers=a, json={"schedule_cron": ""})
    assert r.json()["schedule_cron"] is None
    assert await sched() is None  # schedule removed
    r = await http.patch(f"/v1/connectors/{cid}", headers=a, json={"schedule_cron": "not a cron"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_schedule"
    assert (await http.patch(f"/v1/connectors/{uuid.uuid4()}", headers=a, json={"name": "z"})).status_code == 404
    # sync, last_run
    async with workers():
        r = await http.post(f"/v1/connectors/{cid}/sync", headers=a)
        await wait_task(r.json()["workflow_id"])
    lr = (await http.get("/v1/connectors", headers=a)).json()["connectors"][0]["last_run"]
    assert lr["status"] == "completed" and lr["docs_upserted"] == 1 and lr["errors"] == 0 and lr["error"] is None
    assert lr["finished_at"] and lr["started_at"] and lr["docs_deleted"] == 0
    # delete: 204, gone from the list, documents removed (outbox rows queued for the index)
    r = await http.delete(f"/v1/connectors/{cid}", headers=a)
    assert r.status_code == 204
    assert [c["id"] for c in (await http.get("/v1/connectors", headers=a)).json()["connectors"]] == [manual["id"]]
    async with db.tenant_conn(world["tid"]) as conn:
        docs = await (await conn.execute("SELECT deleted FROM document WHERE connector_id = %s", (cid,))).fetchall()
        assert docs and all(x["deleted"] for x in docs)
    assert (await http.delete(f"/v1/connectors/{cid}", headers=a)).status_code == 404
    assert (await http.post(f"/v1/connectors/{cid}/sync", headers=a)).status_code == 404
    assert (await http.patch(f"/v1/connectors/{cid}", headers=a, json={"name": "z"})).status_code == 404


# ------------------------------------------------------------------ item 3: budget


async def test_budget_effective_affordable_and_up_front_402(world):
    http, a = world["http"], world["admin"]
    me = (await http.get("/v1/me", headers=a)).json()
    b = (await http.get("/v1/budget", headers=a)).json()
    assert b["effective"] == {"scope": "tenant", "limit_usd": 10.0, "spent_usd": 0.0, "reserved_usd": 0.0,
                              "remaining_usd": 10.0}
    assert b["affordable_tiers"] == ["lite", "base", "core", "pro"]
    await set_budget(world["workspace"], f"user:{me['user_id']}", 0.30)
    b = (await http.get("/v1/budget", headers=a)).json()
    assert b["effective"]["scope"] == f"user:{me['user_id']}" and b["effective"]["remaining_usd"] == 0.30
    assert b["affordable_tiers"] == ["lite", "base"]
    await set_budget(world["workspace"], "tenant", 0.04)  # nothing fits any more
    b = (await http.get("/v1/budget", headers=a)).json()
    assert b["effective"]["scope"] == "tenant" and b["affordable_tiers"] == []
    sch = {"type": "object", "properties": {"a": {"type": "string"}}}
    r = await http.post("/v1/research", headers=a, json={"input": "x", "output_schema": sch, "tier": "lite"})
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "budget_exhausted"
    assert r.json()["error"]["details"] == {"scope": "tenant", "remaining_usd": 0.04, "required_usd": 0.05}
    s = (await http.post("/v1/chat/sessions", headers=a)).json()
    r = await http.post(f"/v1/chat/sessions/{s['id']}/messages", headers=a, json={"message": "hi", "tier": "lite"})
    assert r.status_code == 402 and r.json()["error"]["scope"] == "tenant"


async def test_budget_too_low(http):
    for body in ({"budget_usd": 0.5}, {"budget_usd": 0}):
        r = await http.post("/v1/operator/invites", headers=OP, json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == "budget_too_low"
    r = await http.post("/v1/operator/tenants", headers=OP, json={"workspace": "tiny-ws", "admin_email": "a@b.test",
                                                                 "budget_usd": 0.99})
    assert r.status_code == 400 and r.json()["error"]["code"] == "budget_too_low"
    ok = await http.post("/v1/operator/invites", headers=OP, json={"budget_usd": 1.0, "note": "test-iter1"})
    assert ok.status_code == 201
    await http.delete(f"/v1/operator/invites/{ok.json()['id']}", headers=OP)
    t = await http.post("/v1/operator/tenants", headers=OP, json={"workspace": f"w{uuid.uuid4().hex[:8]}",
                                                                 "admin_email": "a@b.test"})
    http.created.append((await http.get("/v1/operator/tenants", headers=OP)).json()[0]["workspace"])
    tid = t.json()["tenant_id"]
    r = await http.patch(f"/v1/operator/tenants/{tid}", headers=OP, json={"budget_usd": 0.2})
    assert r.status_code == 400 and r.json()["error"]["code"] == "budget_too_low"
    r = await http.patch(f"/v1/operator/tenants/{tid}", headers=OP, json={"budget_usd": 2})
    assert r.status_code == 200
    r = await http.patch(f"/v1/operator/tenants/{tid}", headers=OP, json={"budget_usd": None})  # default is fine
    assert r.status_code == 200


# ------------------------------------------------------------------ item 4: operator spend


async def test_operator_usage_comes_from_run_costs(http, tenant_factory):
    t = await tenant_factory("o@acme.test", [])
    tid, uid = t["tenant_id"], t["user_id"]
    now = datetime.now(UTC)
    async with db.tenant_conn(tid) as conn:
        for cost, created in ((0.10, now), (0.25, now), (5.0, datetime(2031, 5, 3, tzinfo=UTC))):
            await conn.execute(
                "INSERT INTO run (tenant_id, user_id, kind, tier, status, input, cost_usd, created_at) "
                "VALUES (%s, %s, 'research', 'lite', 'completed', '{}', %s, %s)", (tid, uid, cost, created))
    # per-model usage rows are written wherever the gateway records spend
    rid = uuid.uuid4()
    res = await budget.reserve(rid, tid, uid, "lite")
    from decimal import Decimal
    await budget.add_spend(res["reservation_id"], tid, Decimal("0.01"), "model-x", 1000, 200)
    lst = {x["id"]: x for x in (await http.get("/v1/operator/tenants", headers=OP)).json()}[str(tid)]
    assert lst["spent_usd_this_month"] == pytest.approx(0.35) and lst["budget_spent_usd"] == 0.0  # ledger unsettled
    u = (await http.get(f"/v1/operator/usage?period={now:%Y-%m}", headers=OP)).json()
    mine = next(x for x in u["tenants"] if x["id"] == str(tid))
    assert mine == {"id": str(tid), "workspace": t["tenant"], "spent_usd": pytest.approx(0.35), "runs": 2}
    assert u["period"] == f"{now:%Y-%m}" and u["total_usd"] >= 0.35
    assert u["total_usd"] == pytest.approx(sum(x["spent_usd"] for x in u["tenants"]))
    mx = next(x for x in u["by_model"] if x["model"] == "model-x")
    assert mx["usd"] == pytest.approx(0.01) and mx["input_tokens"] == 1000 and mx["output_tokens"] == 200
    old = (await http.get("/v1/operator/usage?period=2031-05", headers=OP)).json()
    assert next(x for x in old["tenants"] if x["id"] == str(tid))["spent_usd"] == 5.0 and old["by_model"] == []
    bad = await http.get("/v1/operator/usage?period=2031-13", headers=OP)
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_period"
    assert (await http.get("/v1/operator/usage")).status_code == 401


async def test_operator_approves_roots(http, tenant_factory, tmp_path):
    t = await tenant_factory("r@acme.test", [])
    tid = str(t["tenant_id"])
    d = tmp_path / "docs"
    d.mkdir()
    r = await http.patch(f"/v1/operator/tenants/{tid}", headers=OP, json={"allowed_file_roots": [str(d)]})
    assert r.status_code == 200 and r.json()["allowed_file_roots"] == [str(d.resolve())]
    for bad in (["relative"], ["/nonexistent/dir"], ["/"]):
        r = await http.patch(f"/v1/operator/tenants/{tid}", headers=OP, json={"allowed_file_roots": bad})
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_root"
    lst = {x["id"]: x for x in (await http.get("/v1/operator/tenants", headers=OP)).json()}[tid]
    assert lst["allowed_file_roots"] == [str(d.resolve())]


# ------------------------------------------------------------------ item 6: API contract


async def test_error_envelope_everywhere(world):
    http, a = world["http"], world["admin"]
    r = await http.post("/v1/search", headers=a, json={})
    e = r.json()["error"]
    assert r.status_code == 422 and e["code"] == "invalid_request" and isinstance(e["details"], list)
    assert e["details"][0]["loc"] and "input" not in e["details"][0]
    r = await http.get("/v1/nope", headers=a)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    r = await http.delete("/healthz")
    assert r.status_code == 405 and r.json()["error"]["code"] == "method_not_allowed" and "allow" in r.headers
    r = await http.get("/v1/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
    r = await http.get(f"/v1/runs/{uuid.uuid4()}", headers=a)
    assert r.status_code == 404 and set(r.json()) == {"error"}
    r = await http.get("/v1/tenant", headers=world["member"])
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"


async def test_openapi_document(http):
    doc = (await http.get("/openapi.json")).json()
    schemes = doc["components"]["securitySchemes"]
    assert any(s["type"] == "http" and s["scheme"] == "bearer" for s in schemes.values())
    assert "ErrorResponse" in doc["components"]["schemas"] and "HTTPValidationError" not in doc["components"]["schemas"]
    untyped, unsecured = [], []
    browser_redirects = {"/v1/auth/oidc/start", "/v1/auth/oidc/callback",  # unauthenticated, answer with a 302
                         "/v1/auth/google/start",
                         "/v1/connectors/oauth/callback"}
    capability_links = {"/v1/handoffs/{token}", "/v1/handoffs/{token}/complete",  # the hof_ token is the credential
                        "/v1/auth/google/choose",
                        "/v1/auth/session"}  # GET reads the cookie; POST exchanges the API key in its body  # pre-session Google sign-in: the one-time choice token is
    for path, item in doc["paths"].items():
        if path in browser_redirects:
            assert all(c == "302" or not c.startswith("2") for c in item["get"]["responses"])
            continue
        for method, op in item.items():
            ok = [c for c in op["responses"] if c.startswith("2")]
            if path.startswith("/v1") and not any(op["responses"][c].get("content") for c in ok) \
                    and not any(c == "204" for c in ok):
                untyped.append((method, path))
            if path.startswith("/v1/operator"):
                assert op["tags"] == ["operator"] and {"OperatorToken": []} in op["security"]
            elif path not in ("/healthz", "/llms.txt", "/v1", "/v1/signup", "/v1/signup/config", *capability_links) \
                    and "security" not in op:
                unsecured.append((method, path))
    assert not untyped and not unsecured, (untyped, unsecured)
    for path, method in (("/v1/connectors/{connector_id}", "delete"), ("/v1/runs/{run_id}", "get"),
                         ("/v1/connectors/{connector_id}", "patch")):
        assert "404" in doc["paths"][path][method]["responses"] and "401" in doc["paths"][path][method]["responses"]
    assert "402" in doc["paths"]["/v1/research"]["post"]["responses"]
    assert "403" in doc["paths"]["/v1/connectors"]["post"]["responses"]
    assert doc["paths"]["/v1/runs/{run_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]


async def test_llms_txt_and_service_info(http):
    r = await http.get("/llms.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    for needle in ("Authorization: Bearer", "/v1/search", "/v1/research", "Last-Event-ID", "budget_exhausted", "curl"):
        assert needle in r.text
    r = await http.get("/v1")
    assert r.json() == {"name": "agentsearch", "version": "0.1.0", "docs": "/docs", "llms": "/llms.txt"}
    assert (await http.get("/docs")).status_code == 200
