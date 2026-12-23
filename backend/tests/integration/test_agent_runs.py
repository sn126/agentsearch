"""Agent end to end: real API + real gateway (fake provider) + real task worker + real retrieval.

Runs the gateway and the API in-process on free ports (uvicorn) and a task worker (agentsearch/tasks) in-process
against the live Postgres.
"""
import asyncio
import json
import socket
import uuid

import httpx
import pytest
import uvicorn

from agentsearch import db
from agentsearch.cli import set_budget
from agentsearch.config import settings
from agentsearch.llm.providers import FakeProvider

from ._retrieval_seed import purge_tenant_index, seed_connector, seed_doc

pytestmark = pytest.mark.integration
TERMINAL = ("completed", "failed", "cancelled")


class SwitchableFake(FakeProvider):
    """The real fake provider, optionally slowed down so a run can be stopped mid-stream."""
    delay = 0.0

    async def _events(self, msg):
        async for ev in super()._events(msg):
            if self.delay:
                await asyncio.sleep(self.delay)
            yield ev


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _serve(app) -> tuple[uvicorn.Server, asyncio.Task, str]:
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    server.install_signal_handlers = lambda: None
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    return server, task, f"http://127.0.0.1:{port}"


@pytest.fixture(scope="module")
async def stack():
    from agentsearch.api.app import create_app as create_api
    from agentsearch.llm.gateway import create_app as create_gateway
    from agentsearch.workflows.worker import build_worker

    provider = SwitchableFake()
    gw_server, gw_task, gw_url = await _serve(create_gateway(provider))
    old_gw = settings().llm_gateway_url
    settings().llm_gateway_url = gw_url
    api_server, api_task, api_url = await _serve(create_api())
    worker = build_worker(fire_schedules=False, poll_s=0.2)
    await worker.start()
    yield {"api": api_url, "provider": provider, "worker": worker, "gateway": gw_url}
    await worker.shutdown()
    for s in (api_server, gw_server):
        s.should_exit = True
    await asyncio.gather(api_task, gw_task, return_exceptions=True)
    settings().llm_gateway_url = old_gw


@pytest.fixture
async def world(stack, tenant_factory):
    """Tenant with an eng user and two docs about quarterly revenue (one public, one eng-only)."""
    t = await tenant_factory("alice@acme.test", ["eng"])
    cid = await seed_connector(t["tenant_id"])
    pub = await seed_doc(t["tenant_id"], cid, "public.md", "Revenue summary",
                         "Quarterly revenue was 12 million dollars in Q3, up from 10 million in Q2.", ["public"])
    eng = await seed_doc(t["tenant_id"], cid, "eng.md", "Engineering revenue notes",
                         "Quarterly revenue from the platform team reached 4 million dollars in Q3.", ["group:eng"])
    stack["provider"].delay = 0.0
    h = {"Authorization": f"Bearer {t['api_key']}"}
    async with httpx.AsyncClient(base_url=stack["api"], headers=h, timeout=60) as http:
        yield {**t, "http": http, "docs": {"public": pub, "eng": eng}, "connector_id": cid, **stack}
    await purge_tenant_index(t["tenant_id"])


async def sse(http: httpx.AsyncClient, run_id: str, last_id: int | None = None, limit: int | None = None,
              until=None) -> list[dict]:
    """Read SSE events; stop after `limit` events, when `until(ev)` is true, or at final/error."""
    headers = {"Last-Event-ID": str(last_id)} if last_id is not None else {}
    out: list[dict] = []
    async with http.stream("GET", f"/v1/runs/{run_id}/events", headers=headers, timeout=60) as r:
        assert r.status_code == 200
        ev: dict = {}
        async for line in r.aiter_lines():
            if line.startswith("id:"):
                ev["id"] = int(line[3:].strip())
            elif line.startswith("event:"):
                ev["event"] = line[6:].strip()
            elif line.startswith("data:"):
                ev["data"] = json.loads(line[5:].strip())
            elif line == "" and "id" in ev:
                out.append(ev)
                if ev["event"] in ("final", "error") or (limit and len(out) >= limit) or (until and until(ev)):
                    return out
                ev = {}
    return out


async def wait_run(http, run_id: str, timeout_s: float = 60) -> dict:
    for _ in range(int(timeout_s / 0.25)):
        r = (await http.get(f"/v1/runs/{run_id}")).json()
        if r["status"] in TERMINAL:
            return r
        await asyncio.sleep(0.25)
    raise AssertionError(f"run {run_id} did not finish: {r}")


async def new_session(http) -> str:
    r = await http.post("/v1/chat/sessions", json={"title": "t"})
    assert r.status_code == 201
    return r.json()["id"]


async def rows(tenant_id, sql, params) -> list[dict]:
    async with db.tenant_conn(tenant_id) as conn:
        return await (await conn.execute(sql, params)).fetchall()


# ---------------------------------------------------------------- chat


async def test_chat_turn_stream_resume_basis_provenance(world):
    http = world["http"]
    sid = await new_session(http)
    r = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": "What was quarterly revenue?",
                                                                     "tier": "lite"})
    assert r.status_code == 202
    run_id = r.json()["run_id"]
    first = await sse(http, run_id, limit=3)
    rest = await sse(http, run_id, last_id=first[-1]["id"])
    seqs = [e["id"] for e in first + rest]
    assert seqs == list(range(1, len(seqs) + 1)), seqs  # no gaps, no duplicates
    types = [e["event"] for e in first + rest]
    assert types[0] == "state" and types[-1] == "final"
    assert {"tool_call", "tool_result", "source", "progress", "delta"} <= set(types)
    streamed = "".join(e["data"]["text"] for e in first + rest if e["event"] == "delta")
    run = await wait_run(http, run_id)
    assert run["status"] == "completed" and "[S1]" in run["output"]["answer"] and streamed.startswith(
        run["output"]["answer"][:20])
    cited = {c["doc_id"] for c in run["basis"]["answer"]["citations"]}
    assert cited == set(world["docs"].values())
    assert run["basis"]["answer"]["confidence"] == "medium" and run["index_generation"]
    # provenance: candidate and cited rows name doc versions; run log flushed to PG
    rr = await rows(world["tenant_id"], "SELECT role, doc_id, doc_version FROM run_retrieval WHERE run_id = %s",
                    (run_id,))
    assert {r["role"] for r in rr} == {"candidate", "cited"} and all(r["doc_version"] == 1 for r in rr)
    ev = await rows(world["tenant_id"], "SELECT max(seq) AS m, count(*) AS n FROM run_event WHERE run_id = %s",
                    (run_id,))
    assert ev[0]["m"] == ev[0]["n"] == seqs[-1]
    s = (await http.get(f"/v1/chat/sessions/{sid}")).json()
    assert s["active_run_id"] is None and [m["role"] for m in s["messages"]] == ["user", "assistant"]
    res = await rows(world["tenant_id"], "SELECT status FROM budget_reservation WHERE run_id = %s", (run_id,))
    assert [r["status"] for r in res] == ["settled"]
    # a replay after completion yields the same trace
    replay = await sse(http, run_id)
    assert [e["id"] for e in replay] == seqs


async def test_concurrent_send_409(world):
    http = world["http"]
    sid = await new_session(http)
    body = {"message": "What was quarterly revenue?", "tier": "lite"}
    a, b = await asyncio.gather(http.post(f"/v1/chat/sessions/{sid}/messages", json=body),
                                http.post(f"/v1/chat/sessions/{sid}/messages", json=body))
    assert sorted([a.status_code, b.status_code]) == [202, 409]
    loser = a if a.status_code == 409 else b
    assert loser.json()["error"]["code"] == "run_active"
    winner = (a if a.status_code == 202 else b).json()["run_id"]
    await wait_run(http, winner)
    # the task's singleton key (chat:<session>) is the authority even when active_run_id is clear
    from agentsearch.tasks import queue
    async with db.tenant_conn(world["tenant_id"]) as conn:
        blocker = await queue.enqueue(conn, "run.chat", {}, tenant_id=world["tenant_id"], queue=f"nobody-{uuid.uuid4().hex}",
                                      singleton_key=f"chat:{sid}")
    try:
        r = await http.post(f"/v1/chat/sessions/{sid}/messages", json=body)
        assert r.status_code == 409
        s = (await http.get(f"/v1/chat/sessions/{sid}")).json()
        assert s["active_run_id"] is None and len(s["messages"]) == 2  # the rejected run left no trace
    finally:
        async with db.system_conn() as conn:
            await conn.execute("UPDATE task SET state = 'cancelled' WHERE id = %s", (blocker["id"],))
    r = await http.post(f"/v1/chat/sessions/{sid}/messages", json=body)
    assert r.status_code == 202
    await wait_run(http, r.json()["run_id"])


async def test_stop_cancels_with_partial_answer_and_releases_budget(world):
    http = world["http"]
    await set_budget(world["tenant"], f"user:{world['user_id']}", 5.0)
    world["provider"].delay = 0.3
    sid = await new_session(http)
    # the research loop (a look-up would take the one-call quick path, which has no step 2 to stop in)
    r = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": "What was quarterly revenue?",
                                                                     "tier": "lite", "mode": "research"})
    run_id = r.json()["run_id"]
    seen = await sse(http, run_id, until=lambda e: e["event"] == "delta" and e["data"].get("step") == 2)
    c = await http.post(f"/v1/runs/{run_id}/cancel")
    assert c.status_code == 202
    tail = await sse(http, run_id, last_id=seen[-1]["id"])
    assert tail[-1]["event"] == "final" and tail[-1]["data"]["status"] == "cancelled"
    run = await wait_run(http, run_id)
    assert run["status"] == "cancelled"
    full = "Based on the retrieved sources [S1] and [S2], here is the answer."
    assert run["output"]["answer"] and full.startswith(run["output"]["answer"])  # partial (or just complete)
    res = await rows(world["tenant_id"], "SELECT status FROM budget_reservation WHERE run_id = %s", (run_id,))
    assert [r["status"] for r in res] != ["open"]
    b = await rows(world["tenant_id"], "SELECT spent_usd, reserved_usd FROM budget WHERE scope = %s",
                   (f"user:{world['user_id']}",))
    assert float(b[0]["spent_usd"]) == 0 and float(b[0]["reserved_usd"]) == 0
    assert (await http.post(f"/v1/runs/{run_id}/cancel")).status_code == 409


async def test_read_time_redaction_after_group_removal(world):
    http = world["http"]
    sid = await new_session(http)
    r = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": "What was quarterly revenue?",
                                                                     "tier": "lite"})
    run_id = r.json()["run_id"]
    run = await wait_run(http, run_id)
    assert run["status"] == "completed" and run["redaction"]["redacted_fields"] == []
    async with db.system_conn() as conn:
        await conn.execute("DELETE FROM group_membership WHERE tenant_id = %s AND user_email = %s",
                           (world["tenant_id"], "alice@acme.test"))
    run = (await http.get(f"/v1/runs/{run_id}")).json()
    assert run["output"]["answer"] == {"redacted": True, "reason": "access_changed"}
    assert run["redaction"]["redacted_fields"] == ["answer"]
    eng = [c for c in run["basis"]["answer"]["citations"] if c["doc_id"] == world["docs"]["eng"]]
    assert eng and eng[0]["excerpt"] is None
    assert "4 million" not in json.dumps(run)
    s = (await http.get(f"/v1/chat/sessions/{sid}")).json()
    assert s["messages"][1]["content"] == {"redacted": True, "reason": "access_changed"}
    replay = await sse(http, run_id)
    blob = json.dumps(replay)
    assert "4 million" not in blob and "Engineering revenue notes" not in blob
    assert replay[-1]["data"]["output"]["answer"]["redacted"] is True


# ---------------------------------------------------------------- research


SCHEMA = {"type": "object", "required": ["company", "facts"],
          "properties": {"company": {"type": "string"},
                         "facts": {"type": "array", "items": {"type": "string"}}}}


async def test_research_structured_output_with_basis_and_verification(world):
    http = world["http"]
    r = await http.post("/v1/research", json={"input": "Summarize quarterly revenue", "output_schema": SCHEMA,
                                              "tier": "core"})
    assert r.status_code == 202
    run_id = r.json()["run_id"]
    run = await wait_run(http, run_id, 120)
    assert run["status"] == "completed", run
    import jsonschema
    jsonschema.validate(run["output"], SCHEMA)
    assert run["basis"], run
    first = next(iter(run["basis"].values()))
    assert first["confidence"] in ("high", "medium", "low") and first["citations"]  # structure, not model judgement
    for fb in run["basis"].values():
        for c in fb["citations"]:
            assert c["doc_id"] in world["docs"].values() and c["doc_version"] == 1 and c["sid"].startswith("S")
    ver = await rows(world["tenant_id"], "SELECT outcome FROM verification WHERE run_id = %s", (run_id,))
    assert ver and {v["outcome"] for v in ver} <= {"ok", "unsupported", "error", "changed"}
    cited = await rows(world["tenant_id"], "SELECT 1 FROM run_retrieval WHERE run_id = %s AND role = 'cited'",
                       (run_id,))
    assert cited
    events = await sse(http, run_id)
    assert events[-1]["event"] == "final" and any(e["event"] == "delta" and e["data"]["channel"] == "output"
                                                  for e in events)


async def test_research_budget_exhausted(world, monkeypatch):
    """A run that is admitted but cannot reserve (the up-front check raced) fails with error.code budget_exhausted."""
    from agentsearch.api.routers import research as research_router

    async def admit(*_a, **_k):
        return None

    monkeypatch.setattr(research_router.budget, "check_affordable", admit)
    http = world["http"]
    scope = f"user:{world['user_id']}"
    await set_budget(world["tenant"], scope, 0.01)  # below the lite tier's 0.05
    r = await http.post("/v1/research", json={"input": "x", "output_schema": SCHEMA, "tier": "lite"})
    assert r.status_code == 202
    run = await wait_run(http, r.json()["run_id"])
    assert run["status"] == "failed" and run["error"]["code"] == "budget_exhausted" and run["output"] is None
    assert run["error"]["message"]
    b = await rows(world["tenant_id"], "SELECT spent_usd, reserved_usd FROM budget WHERE scope = %s", (scope,))
    assert float(b[0]["spent_usd"]) == 0 and float(b[0]["reserved_usd"]) == 0
    res = await rows(world["tenant_id"], "SELECT 1 FROM budget_reservation WHERE run_id = %s", (run["id"],))
    assert res == []
    ev = await sse(http, run["id"])
    assert ev[-1]["event"] == "error" and ev[-1]["data"]["error"]["code"] == "budget_exhausted"


async def test_up_front_402_and_budget_view(world):
    http = world["http"]
    scope = f"user:{world['user_id']}"
    await set_budget(world["tenant"], scope, 0.30)  # fits lite and base (0.25), not core (1.00)
    b = (await http.get("/v1/budget")).json()
    assert b["effective"]["scope"] == scope and b["effective"]["remaining_usd"] == 0.30
    assert b["affordable_tiers"] == ["lite", "base"]
    r = await http.post("/v1/research", json={"input": "x", "output_schema": SCHEMA, "tier": "core"})
    assert r.status_code == 402
    e = r.json()["error"]
    assert e["code"] == "budget_exhausted" and e["scope"] == scope
    assert e["details"] == {"scope": scope, "remaining_usd": 0.30, "required_usd": 1.0}
    sid = await new_session(http)
    r = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": "hi", "tier": "pro"})
    assert r.status_code == 402 and r.json()["error"]["details"]["required_usd"] == 4.0
    s = (await http.get(f"/v1/chat/sessions/{sid}")).json()
    assert s["messages"] == [] and s["active_run_id"] is None  # nothing was started
    ok = await http.post("/v1/research", json={"input": "x", "output_schema": SCHEMA, "tier": "base"})
    assert ok.status_code == 202


async def test_runs_are_owner_only(world, tenant_factory):
    http = world["http"]
    r = await http.post("/v1/research", json={"input": "x", "output_schema": SCHEMA, "tier": "lite"})
    run_id = r.json()["run_id"]
    other = await tenant_factory("bob@acme.test", [], tenant=world["tenant"])
    h = {"Authorization": f"Bearer {other['api_key']}"}
    assert (await http.get(f"/v1/runs/{run_id}", headers=h)).status_code == 404
    assert (await http.post(f"/v1/runs/{run_id}/cancel", headers=h)).status_code == 404
    await wait_run(http, run_id)
