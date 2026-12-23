"""Access log and service accounts through the real stack: completed chat and research runs write access-log rows, and a service
account's own budget is charged. (Fixtures and helpers come from test_agent_runs.)"""
import httpx
import pytest

from agentsearch import audit, db

from .test_agent_runs import SCHEMA, stack, wait_run, world  # noqa: F401  (fixtures)

pytestmark = pytest.mark.integration


async def rows(tid, **where):
    sql = "SELECT * FROM access_log WHERE tenant_id = %s" + "".join(f" AND {k} = %s" for k in where) + " ORDER BY id"
    async with db.system_conn() as conn:
        return await (await conn.execute(sql, (tid, *where.values()))).fetchall()


async def test_completed_runs_are_logged_with_key_and_request_id(world):
    http, tid = world["http"], world["tenant_id"]
    admin = {"Authorization": http.headers["Authorization"]}
    r = await http.post("/v1/tenant/service-accounts", json={
        "name": "runner", "scopes": ["chat", "research"], "groups": ["eng"], "monthly_budget_usd": 2.0})
    assert r.status_code == 201, r.text
    sa = r.json()
    async with httpx.AsyncClient(base_url=str(http.base_url), headers={"Authorization": f"Bearer {sa['api_key']}"},
                                 timeout=60) as svc:
        s = await svc.post("/v1/chat/sessions")
        sid = s.json()["id"]
        r = await svc.post(f"/v1/chat/sessions/{sid}/messages", headers={"X-Request-Id": "req-chat-42"},
                           json={"message": "What was quarterly revenue?", "tier": "lite"})
        assert r.status_code == 202 and r.headers["x-request-id"] == "req-chat-42"
        chat_run = r.json()["run_id"]
        run = await wait_run(svc, chat_run)
        assert run["status"] == "completed"
        r = await svc.post("/v1/research", json={"input": "Summarize quarterly revenue", "output_schema": SCHEMA,
                                                 "tier": "core"})
        research_run = r.json()["run_id"]
        res = await wait_run(svc, research_run, 120)
        assert res["status"] == "completed"
        await svc.get(f"/v1/runs/{chat_run}")
        # its own budget scope was created lazily and charged
        b = (await svc.get("/v1/budget")).json()
        user_scope = next(x for x in b["scopes"] if x["scope"].startswith("user:"))
        assert user_scope["limit_usd"] == 2.0 and user_scope["spent_usd"] == pytest.approx(
            run["cost_usd"] + res["cost_usd"], abs=1e-6)
        assert (await svc.get("/v1/tenant/audit")).status_code == 403
    await audit.drain()
    (chat_row,) = await rows(tid, action="chat")
    assert str(chat_row["run_id"]) == chat_run and chat_row["actor_kind"] == "service"
    assert str(chat_row["actor_user_id"]) == sa["user_id"] and str(chat_row["key_id"]) == sa["key_id"]
    assert chat_row["request_id"] == "req-chat-42" and chat_row["query"] == "What was quarterly revenue?"
    assert set(world["docs"].values()) <= set(chat_row["doc_ids"])  # basis and retrieved set
    (res_row,) = await rows(tid, action="research")
    assert str(res_row["run_id"]) == research_run and res_row["doc_ids"] and str(res_row["key_id"]) == sa["key_id"]
    reads = await rows(tid, action="run_read", run_id=chat_run)
    assert reads and reads[-1]["actor_kind"] == "service"
    # the admin sees all of it, newest first, with the service account's email
    items = (await http.get("/v1/tenant/audit", params={"user_id": sa["user_id"], "limit": 100})).json()["items"]
    assert {i["action"] for i in items} >= {"chat", "research", "run_read"}
    assert all(i["actor_email"] == "runner@service." + world["tenant"] for i in items)
    listing = (await http.get("/v1/tenant/service-accounts")).json()[0]
    assert listing["spent_usd_this_month"] == pytest.approx(run["cost_usd"] + res["cost_usd"], abs=1e-6)
    assert listing["last_used_at"] is not None and admin
