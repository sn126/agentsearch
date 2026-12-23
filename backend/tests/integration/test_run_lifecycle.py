"""Runs never stay `running` forever: finalize on the hard deadline, the reaper, and an event
stream that ends for a run that ended without a terminal event. Real Postgres, Valkey, gateway and API."""
import asyncio
import json
import uuid

import httpx
import pytest

from agentsearch import db, runlog
from agentsearch.cli import set_budget
from agentsearch.llm import budget

from .test_agent_runs import rows, sse, stack  # noqa: F401  (fixtures)

pytestmark = pytest.mark.integration


@pytest.fixture
async def t(stack, tenant_factory):
    info = await tenant_factory("alice@acme.test", ["eng"])
    await set_budget(info["tenant"], f"user:{info['user_id']}", 5.0)
    async with httpx.AsyncClient(base_url=stack["api"], timeout=60,
                                 headers={"Authorization": f"Bearer {info['api_key']}"}) as http:
        yield {**info, **stack, "http": http}


async def make_run(t, *, status="running", age_s=0, workflow_id=None, reserve=True, session=True) -> dict:
    """A chat run row (+ session, + open reservation) as the API and agent_start_run would leave it."""
    run_id, sid = str(uuid.uuid4()), None
    async with db.tenant_conn(t["tenant_id"]) as conn:
        if session:
            sid = str((await (await conn.execute(
                "INSERT INTO chat_session (tenant_id, user_id, title) VALUES (%s, %s, 't') RETURNING id",
                (t["tenant_id"], t["user_id"]))).fetchone())["id"])
        await conn.execute(
            """INSERT INTO run (id, tenant_id, user_id, kind, session_id, tier, status, input, workflow_id, created_at)
               VALUES (%s, %s, %s, 'chat', %s, 'base', %s, %s, %s, now() - make_interval(secs => %s))""",
            (run_id, t["tenant_id"], t["user_id"], sid, status, json.dumps({"message": "q"}),
             workflow_id or f"chat-{sid or uuid.uuid4()}", age_s))
        if sid:
            await conn.execute("UPDATE chat_session SET active_run_id = %s WHERE id = %s", (run_id, sid))
    res = None
    if reserve:
        res = (await budget.reserve(run_id, t["tenant_id"], t["user_id"], "base"))["reservation_id"]
        async with db.system_conn() as conn:
            await conn.execute("UPDATE budget_reservation SET created_at = now() - make_interval(secs => %s) "
                               "WHERE id = %s", (age_s, res))
    await runlog.append(run_id, "state", {"state": "running"})
    return {"run_id": run_id, "session_id": sid, "reservation_id": res}


async def run_row(t, run_id) -> dict:
    return (await rows(t["tenant_id"], "SELECT * FROM run WHERE id = %s", (run_id,)))[0]


async def reservation(t, res_id) -> str:
    return (await rows(t["tenant_id"], "SELECT status FROM budget_reservation WHERE id = %s", (res_id,)))[0]["status"]


async def reserved_usd(t) -> float:
    b = await rows(t["tenant_id"], "SELECT reserved_usd FROM budget WHERE scope = %s", (f"user:{t['user_id']}",))
    return float(b[0]["reserved_usd"])


# ---------------------------------------------------------------- (a) hard deadline -> finalize


async def test_finalize_timed_out_keeps_partial_releases_budget_and_ends_stream(t):
    """What the workflow does on its hard deadline: agent_finalize(status=failed, error=timed_out)."""
    from agentsearch.workflows.activities import finalize

    r = await make_run(t)
    await runlog.append(r["run_id"], "delta", {"step": 1, "channel": "answer", "text": "Revenue grew "})
    await runlog.append(r["run_id"], "delta", {"step": 1, "channel": "answer", "text": "in Q3"})
    ctx = {"run_id": r["run_id"], "tenant_id": t["tenant_id"], "user_id": t["user_id"], "kind": "chat",
           "tier": "base", "session_id": r["session_id"]}
    out = await finalize({
        "ctx": ctx, "status": "failed", "error": "timed_out", "sources": [], "reservation_id": r["reservation_id"],
        "cost_usd": 0.0, "answer": None, "partial_step": 1})
    assert out["status"] == "failed" and out["output"]["answer"].startswith("Revenue grew in Q3")
    row = await run_row(t, r["run_id"])
    assert row["status"] == "failed" and row["error"] == "timed_out" and row["finished_at"] is not None
    assert await reservation(t, r["reservation_id"]) == "released" and await reserved_usd(t) == 0
    stored = await rows(t["tenant_id"], "SELECT type, data FROM run_event WHERE run_id = %s ORDER BY seq",
                        (r["run_id"],))
    assert stored[-1]["type"] == "error" and stored[-1]["data"]["error"]["code"] == "timed_out"
    evs = await sse(t["http"], r["run_id"])
    assert evs[-1]["event"] == "error" and evs[-1]["data"]["error"]["code"] == "timed_out"
    assert evs[-1]["data"]["error"]["message"].startswith("The run took longer")
    assert evs[-1]["data"]["output"]["answer"].startswith("Revenue grew in Q3")
    s = (await t["http"].get(f"/v1/chat/sessions/{r['session_id']}")).json()
    assert s["active_run_id"] is None


# ---------------------------------------------------------------- (b) reaper


async def test_reaper_closes_stale_and_orphaned_runs_and_releases_budget(t):
    from agentsearch.workflows.run_reaper import reap

    stale = await make_run(t, age_s=3600)  # far past base wall_s (180 s) + margin
    gone = await make_run(t, age_s=90, workflow_id=f"chat:{uuid.uuid4()}")  # young, but it has no task
    fresh = await make_run(t, age_s=0)  # just started: never touched
    old_failed = await make_run(t, status="failed", age_s=600)  # closed lazily before, budget still held
    assert await reserved_usd(t) == pytest.approx(4 * 0.25)

    got = await reap(tenant_id=t["tenant_id"])
    assert got["runs"] == 2 and got["reservations"] == 1
    for r in (stale, gone):
        row = await run_row(t, r["run_id"])
        assert row["status"] == "failed" and row["error"] == "abandoned"
        assert await reservation(t, r["reservation_id"]) == "released"
        evs = await runlog.read(uuid.UUID(t["tenant_id"]), r["run_id"])
        assert evs[-1].type == "error" and evs[-1].data["error"]["code"] == "abandoned"
        sess = await rows(t["tenant_id"], "SELECT active_run_id FROM chat_session WHERE id = %s",
                          (r["session_id"],))
        assert sess[0]["active_run_id"] is None
    assert (await run_row(t, fresh["run_id"]))["status"] == "running"
    assert await reservation(t, fresh["reservation_id"]) == "open"
    assert await reservation(t, old_failed["reservation_id"]) == "released"
    assert await reserved_usd(t) == pytest.approx(0.25)  # only the live run still holds budget

    again = await reap(tenant_id=t["tenant_id"])  # idempotent
    assert again["runs"] == 0 and again["reservations"] == 0
    evs = await runlog.read(uuid.UUID(t["tenant_id"]), stale["run_id"])
    assert [e.type for e in evs].count("error") == 1


async def test_reaper_leaves_runs_with_a_live_task_alone(t):
    from agentsearch.tasks import queue
    from agentsearch.workflows.run_reaper import reap

    r = await make_run(t, age_s=90)  # young enough that only a missing task would justify reaping it
    async with db.tenant_conn(t["tenant_id"]) as conn:  # queued where no worker looks: live, not running yet
        await queue.enqueue(conn, "run.chat", {}, tenant_id=t["tenant_id"], queue=f"nobody-{uuid.uuid4().hex}",
                            idempotency_key=f"run:{r['run_id']}")
    got = await reap(tenant_id=t["tenant_id"])
    assert got["runs"] == 0 and (await run_row(t, r["run_id"]))["status"] == "running"


async def test_reaper_closes_orphaned_sync_runs(t):
    from agentsearch.workflows.run_reaper import reap

    async with db.tenant_conn(t["tenant_id"]) as conn:
        cid = (await (await conn.execute(
            "INSERT INTO connector (tenant_id, kind, name, config) VALUES (%s, 'files', 'f', '{}') RETURNING id",
            (t["tenant_id"],))).fetchone())["id"]
        sr = (await (await conn.execute(  # e.g. a Temporal sync cut off by the migration
            "INSERT INTO sync_run (tenant_id, connector_id, workflow_id, started_at) "
            "VALUES (%s, %s, 'sync-x', now() - interval '10 minutes') RETURNING id", (t["tenant_id"], cid))).fetchone())["id"]
    got = await reap(tenant_id=t["tenant_id"])
    assert got["sync_runs"] == 1
    row = (await rows(t["tenant_id"], "SELECT status, errors, finished_at FROM sync_run WHERE id = %s", (sr,)))[0]
    assert row["status"] == "failed" and row["finished_at"] and "interrupted" in row["errors"][-1]["error"]


# ---------------------------------------------------------------- (c) event stream ends


async def test_stream_ends_for_terminal_run_without_terminal_event(t):
    r = await make_run(t, reserve=False)
    async with db.tenant_conn(t["tenant_id"]) as conn:
        await conn.execute("UPDATE run SET status = 'failed', finished_at = now() WHERE id = %s", (r["run_id"],))
    evs = await asyncio.wait_for(sse(t["http"], r["run_id"]), 10)
    assert [e["event"] for e in evs] == ["state", "error"]
    assert evs[-1]["data"]["status"] == "failed" and evs[-1]["data"]["error"]["code"] == "abandoned"


async def test_stream_following_a_run_ends_when_it_is_closed_without_event(t, monkeypatch):
    from agentsearch.api.routers import runs

    monkeypatch.setattr(runs, "STATUS_POLL_MS", 300)
    r = await make_run(t, reserve=False)
    reader = asyncio.create_task(sse(t["http"], r["run_id"]))
    await asyncio.sleep(1.0)
    assert not reader.done()  # still following the live run
    async with db.tenant_conn(t["tenant_id"]) as conn:  # e.g. closed by another path, no event written
        await conn.execute("UPDATE run SET status = 'failed', error = 'abandoned', finished_at = now() "
                           "WHERE id = %s", (r["run_id"],))
    evs = await asyncio.wait_for(reader, 10)
    assert evs[-1]["event"] == "error" and evs[-1]["data"]["error"]["code"] == "abandoned"
    assert evs[-1]["data"]["error"]["message"] == "The run stopped unexpectedly and was closed."
