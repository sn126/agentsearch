"""Operator/admin health, request counting, alerts, operator status, bulk key revoke, config."""
import json
import uuid

import httpx
import pytest
import respx

from agentsearch import alerts, db, metrics, runlog
from agentsearch.api.app import create_app
from agentsearch.cli import bootstrap
from agentsearch.config import Settings, settings

pytestmark = pytest.mark.integration
OP = {"Authorization": "Bearer op-secret"}


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
async def http(monkeypatch):
    monkeypatch.setattr(settings(), "admin_token", "op-secret")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        yield c


# ------------------------------------------------------------------ health permissions
async def test_health_permission_matrix(http, tenant_factory):
    admin = await tenant_factory("boss@acme.test")
    member = await bootstrap(admin["tenant"], "worker@acme.test", [])
    sa = await http.post("/v1/tenant/service-accounts", headers=bearer(admin["api_key"]),
                         json={"name": f"bot-{uuid.uuid4().hex[:6]}", "scopes": ["search"]})
    assert sa.status_code == 201, sa.text

    r = await http.get("/v1/admin/health", headers=OP)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["outbox_pending"] >= 0 and {"tei_embed", "tei_rerank", "tei_rerank_fast"} <= set(j)
    r = await http.get("/v1/admin/health", headers=bearer(admin["api_key"]))
    assert r.status_code == 200 and r.json()["outbox_pending"] == 0
    for h in (bearer(member["api_key"]), bearer(sa.json()["api_key"])):
        r = await http.get("/v1/admin/health", headers=h)
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden", r.text
    assert (await http.get("/v1/admin/health")).status_code == 401
    assert (await http.get("/v1/admin/health", headers=bearer("ask_nope"))).status_code == 401
    assert (await http.get("/v1/admin/health", headers={"Authorization": "Bearer op-wrong"})).status_code == 401
    sec = (await http.get("/openapi.json")).json()["paths"]["/v1/admin/health"]["get"]["security"]
    assert {"ApiKey", "OperatorToken"} <= {k for s in sec for k in s}


# ------------------------------------------------------------------ request counting
async def test_middleware_counts_2xx_and_5xx(monkeypatch):
    minute = 10_000_000 + uuid.uuid4().int % 1_000_000  # a bucket nobody else uses
    monkeypatch.setattr(metrics, "_minute", lambda now=None: minute)
    app = create_app()

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaboom")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                 base_url="http://t") as c:
        assert (await c.get("/v1")).status_code == 200
        assert (await c.get("/v1")).status_code == 200
        assert (await c.get("/healthz")).status_code == 200  # excluded
        assert (await c.get("/nope")).status_code == 404
        r = await c.get("/boom")
        assert r.status_code == 500 and r.json()["error"]["code"] == "internal_error"
    await metrics.drain()
    try:
        assert await metrics.http_counts(1) == (4, 1)
    finally:
        await runlog.client().delete(f"as:http:{minute}:total", f"as:http:{minute}:5xx")


async def test_middleware_survives_valkey_failure(monkeypatch):
    def broken():
        raise ConnectionError("valkey down")

    monkeypatch.setattr(runlog, "client", broken)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        assert (await c.get("/v1")).status_code == 200
    await metrics.drain()


# ------------------------------------------------------------------ alerts
@pytest.fixture
async def alert_env(monkeypatch):
    monkeypatch.setattr(settings(), "alert_webhook_url", "http://hook.test/slack")
    state = {"on": True}

    async def fake_rule():
        if not state["on"]:
            return []
        return [alerts.finding("wdtest_rule", "wdtest:one", "critical", "something is on fire", n=1)]

    monkeypatch.setattr(alerts, "RULES", {"wdtest_rule": fake_rule})
    yield state
    async with db.system_conn() as conn:
        await conn.execute("DELETE FROM alert_state WHERE key LIKE 'wdtest:%' OR key LIKE 'alerts_rule_error:wdtest%'")


PREFIXES = ("wdtest:", "alerts_rule_error:wdtest")


async def test_alert_dedupe_fire_once_resolve_once(alert_env):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post("http://hook.test/slack").mock(return_value=httpx.Response(200))
        s1 = await alerts.evaluate_and_notify(PREFIXES)
        s2 = await alerts.evaluate_and_notify(PREFIXES)
        assert s1["fired"] == ["wdtest:one"] and s2["fired"] == [] and s2["resolved"] == []
        assert route.call_count == 1
        body = json.loads(route.calls[0].request.content)
        assert body["text"] == ":rotating_light: FIRING [agentsearch] wdtest_rule: something is on fire"
        assert body["status"] == "firing" and body["key"] == "wdtest:one" and body["severity"] == "critical"
        alert_env["on"] = False
        s3 = await alerts.evaluate_and_notify(PREFIXES)
        s4 = await alerts.evaluate_and_notify(PREFIXES)
        assert s3["resolved"] == ["wdtest:one"] and s4["resolved"] == []
        assert route.call_count == 2
        body = json.loads(route.calls[1].request.content)
        assert body["status"] == "resolved" and body["text"].startswith(":white_check_mark: RESOLVED [agentsearch]")
        alert_env["on"] = True  # fires again after a resolve
        assert (await alerts.evaluate_and_notify(PREFIXES))["fired"] == ["wdtest:one"]
        assert route.call_count == 3


async def test_alert_webhook_failure_does_not_roll_back_state(alert_env):
    with respx.mock() as mock:
        mock.post("http://hook.test/slack").mock(side_effect=httpx.ConnectError("down"))
        assert (await alerts.evaluate_and_notify(PREFIXES))["fired"] == ["wdtest:one"]
        assert (await alerts.evaluate_and_notify(PREFIXES))["fired"] == []  # state was kept, no re-fire
    async with db.system_conn() as conn:
        r = await (await conn.execute("SELECT firing FROM alert_state WHERE key = 'wdtest:one'")).fetchone()
    assert r["firing"] is True


async def test_failing_rule_is_reported_and_does_not_stop_others(alert_env, monkeypatch):
    async def boom():
        raise RuntimeError("db unreachable")

    monkeypatch.setattr(alerts, "RULES", {**alerts.RULES, "wdtest_boom": boom})
    with respx.mock() as mock:
        mock.post("http://hook.test/slack").mock(return_value=httpx.Response(200))
        s = await alerts.evaluate_and_notify(PREFIXES)
        assert sorted(s["fired"]) == ["alerts_rule_error:wdtest_boom", "wdtest:one"]
        assert s["rule_errors"] == ["wdtest_boom"]
        # the failing rule's alerts are not resolved just because it could not run
        monkeypatch.setattr(alerts, "RULES", {"wdtest_rule": alerts.RULES["wdtest_rule"], "wdtest_boom": boom})
        alert_env["on"] = False
        s = await alerts.evaluate_and_notify(PREFIXES)
        assert s["resolved"] == ["wdtest:one"]


async def test_sync_failed_and_spend_rules(tenant_factory, monkeypatch):
    t = await tenant_factory("a@acme.test")
    async with db.system_conn() as conn:
        c = await (await conn.execute(
            "INSERT INTO connector (tenant_id, kind, name) VALUES (%s, 'files', 'docs-drive') RETURNING id",
            (t["tenant_id"],))).fetchone()
        await conn.execute("INSERT INTO sync_run (tenant_id, connector_id, workflow_id, status, finished_at) "
                           "VALUES (%s, %s, 'wf-x', 'failed', now())", (t["tenant_id"], c["id"]))
    found = [f for f in await alerts.rule_sync_failed() if f["key"] == f"sync_failed:{c['id']}"]
    assert len(found) == 1 and t["tenant"] in found[0]["message"] and "docs-drive" in found[0]["message"]
    monkeypatch.setattr(settings(), "alert_spend_usd", -1.0)
    assert [f["key"] for f in await alerts.rule_spend_total()] == ["spend_total"]
    monkeypatch.setattr(settings(), "alert_spend_usd", 1e12)
    assert await alerts.rule_spend_total() == []


async def test_error_rate_rule_needs_minimum_volume(monkeypatch):
    async def counts(_m):
        return counts.value

    monkeypatch.setattr(metrics, "http_counts", counts)
    counts.value = (10, 10)
    assert await alerts.rule_error_rate() == []  # all failing, but too few requests
    counts.value = (100, 5)
    assert await alerts.rule_error_rate() == []  # exactly 5%
    counts.value = (100, 6)
    assert [f["key"] for f in await alerts.rule_error_rate()] == ["error_rate"]


# ------------------------------------------------------------------ operator status and revoke
async def test_operator_status_shape(http):
    r = await http.get("/v1/operator/status")
    assert r.status_code == 401
    r = await http.get("/v1/operator/status", headers=OP)
    assert r.status_code == 200, r.text
    j = r.json()
    assert set(j) == {"alerts", "components", "last_evaluated_at"} and isinstance(j["alerts"], list)
    assert {"postgres", "opensearch", "valkey", "tasks", "tei_embed", "tei_rerank", "tei_rerank_fast",
            "projector_lag_seconds"} <= set(j["components"])
    assert j["components"]["postgres"] == "ok" and j["components"]["valkey"] == "ok"


async def test_status_lists_firing_alerts(http):
    key = "wdtest:status"
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO alert_state (key, rule, severity, firing, message, first_fired_at) "
                           "VALUES (%s, 'wdtest_rule', 'warning', true, 'm', now())", (key,))
    try:
        j = (await http.get("/v1/operator/status", headers=OP)).json()
        row = next(a for a in j["alerts"] if a["key"] == key)
        assert row["severity"] == "warning" and row["details"] == {} and j["last_evaluated_at"] is not None
    finally:
        async with db.system_conn() as conn:
            await conn.execute("DELETE FROM alert_state WHERE key = %s", (key,))


async def test_bulk_revoke_keys(http, tenant_factory):
    admin = await tenant_factory("boss@acme.test")
    member = await bootstrap(admin["tenant"], "worker@acme.test", [])
    other = await tenant_factory("o@other.test")
    url = f"/v1/operator/tenants/{admin['tenant_id']}/revoke-keys"
    assert (await http.post(url, json={})).status_code == 401
    r = await http.post(f"/v1/operator/tenants/{uuid.uuid4()}/revoke-keys", headers=OP, json={})
    assert r.status_code == 404
    r = await http.post(url, headers=OP, json={"user_id": str(member["user_id"])})
    assert r.status_code == 200 and r.json() == {"tenant_id": str(admin["tenant_id"]), "revoked": 1}
    assert (await http.get("/v1/me", headers=bearer(member["api_key"]))).status_code == 401
    assert (await http.get("/v1/me", headers=bearer(admin["api_key"]))).status_code == 200
    r = await http.post(url, headers=OP, json={"kinds": ["session"]})
    assert r.json()["revoked"] == 0
    r = await http.post(url, headers=OP, json={})
    assert r.json()["revoked"] == 1
    assert (await http.get("/v1/me", headers=bearer(admin["api_key"]))).status_code == 401
    assert (await http.get("/v1/me", headers=bearer(other["api_key"]))).status_code == 200
    assert (await http.post(url, headers=OP, json={"kinds": ["bogus"]})).status_code == 422


# ------------------------------------------------------------------ config
def test_public_url_derivation_and_cors():
    s = Settings(_env_file=None, public_url="https://search.example.com/")
    assert s.public_api_url == "https://search.example.com" and s.web_url == "https://search.example.com"
    assert "https://search.example.com" in s.cors_origin_list()
    s = Settings(_env_file=None, public_url="https://x.example", web_url="https://web.example")
    assert s.public_api_url == "https://x.example" and s.web_url == "https://web.example"
    s = Settings(_env_file=None, cors_origins=" https://a.example/ , https://b.example,,https://a.example")
    assert s.cors_origin_list() == ["https://a.example", "https://b.example"]
    s = Settings(_env_file=None)
    assert s.cors_origin_list() == ["http://localhost:3000"]
