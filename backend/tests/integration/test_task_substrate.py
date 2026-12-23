"""Gate tests of the Postgres task substrate: real worker processes killed with SIGKILL mid-task,
mid-run, mid-sync and mid-schedule lose and duplicate nothing; deadlines are enforced; with two workers every
schedule fires exactly once. Workers run task_worker_harness.py with a short lease."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from support import allow_file_roots

from agentsearch import db, runlog
from agentsearch.cli import set_budget
from agentsearch.config import settings
from agentsearch.tasks import cron, queue, schedules
from agentsearch.tasks.worker import Kind, Worker

from ._retrieval_seed import purge_tenant_index, seed_connector, seed_doc
from .task_worker_harness import EFFECT_DDL

pytestmark = pytest.mark.integration
HARNESS = Path(__file__).parent / "task_worker_harness.py"
LEASE_S = 2.0


class Proc:
    def __init__(self, name: str, p: subprocess.Popen):
        self.name, self.p = name, p

    def kill9(self) -> float:
        os.kill(self.p.pid, signal.SIGKILL)
        self.p.wait(10)
        return time.monotonic()

    def stop(self) -> None:
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait(10)


@pytest.fixture
async def spawn(tmp_path):
    procs: list[Proc] = []

    async def start(name: str, queues: str, **env: str) -> Proc:
        e = {**os.environ, "AS_TASK_LEASE_S": str(LEASE_S), "AS_TASK_POLL_S": "0.2", "AS_WORKER_QUEUES": queues,
             "HARNESS_FIRE_KINDS": "", **env}
        log = open(tmp_path / f"worker-{name}.log", "w")
        p = subprocess.Popen([sys.executable, str(HARNESS), name], stdout=subprocess.PIPE, stderr=log, env=e,
                             text=True, cwd=str(HARNESS.parent))
        proc = Proc(name, p)
        procs.append(proc)
        line = await asyncio.wait_for(asyncio.to_thread(p.stdout.readline), 60)
        assert line.strip() == "READY", f"worker {name} did not start; see {tmp_path}/worker-{name}.log"
        return proc

    async with db.system_conn() as conn:
        await conn.execute(EFFECT_DDL)
    yield start
    for p in procs:
        p.stop()


async def until(pred, timeout_s: float = 60, every: float = 0.1, what: str = "condition"):
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        v = await pred()
        if v:
            return v
        await asyncio.sleep(every)
    raise AssertionError(f"timed out waiting for {what}")


async def sysq(sql: str, *args) -> list[dict]:
    async with db.system_conn() as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def effects(task_id) -> list[tuple]:
    rows = await sysq("SELECT attempt, worker, phase FROM test_task_effect WHERE task_id = %s ORDER BY at",
                      str(task_id))
    return [(r["attempt"], r["worker"], r["phase"]) for r in rows]


async def enqueue_effect(sleep_s: float, **kw) -> dict:
    async with db.system_conn() as conn:
        return await queue.enqueue(conn, "test.effect", {"sleep_s": sleep_s}, queue="testq", **kw)


# ---------------------------------------------------------------- generic: kill mid-task


async def test_kill9_mid_task_is_retried_once_on_another_worker(spawn):
    a = await spawn("A", "testq:2")
    t = await enqueue_effect(4)
    await until(lambda: effects(t["id"]), what="A to start the task")
    killed = a.kill9()
    await spawn("B", "testq:2")
    row = await queue.wait(t["id"], 30)
    recovered = time.monotonic() - killed
    assert row["state"] == "completed" and row["attempts"] == 2 and row["result"] == {"worker": "B", "attempt": 2}
    assert await effects(t["id"]) == [(1, "A", "start"), (2, "B", "start"), (2, "B", "done")]  # done exactly once
    assert recovered < LEASE_S + 4 + 5  # lease expiry + sweep + the 4 s task itself (+ slack)


async def test_retries_with_backoff_then_failure_hook():
    calls, hooked = [], []

    async def flaky(task):
        calls.append((task.attempt, time.monotonic()))
        raise RuntimeError(f"boom {task.attempt}")

    async def on_failure(task, reason):
        hooked.append((task.attempt, reason))

    q = f"t-{uuid.uuid4().hex[:8]}"
    async with db.system_conn() as conn:
        t = await queue.enqueue(conn, "test.flaky", {}, queue=q, max_attempts=3)
    delays = []
    real_backoff = queue.backoff_s

    def recorded_backoff(attempt):
        delays.append(real_backoff(attempt))
        return delays[-1]

    queue_backoff = queue.BACKOFF_BASE_S
    queue.BACKOFF_BASE_S, queue.backoff_s = 0.3, recorded_backoff
    try:
        async with Worker({"test.flaky": Kind("test.flaky", flaky, on_failure=on_failure)}, {q: 1}, lease_s=5,
                          poll_s=0.1, fire_schedules=False):
            row = await queue.wait(t["id"], 30)
    finally:
        queue.BACKOFF_BASE_S, queue.backoff_s = queue_backoff, real_backoff
    assert row["state"] == "failed" and row["attempts"] == 3 and "boom 3" in row["error"]
    assert [c[0] for c in calls] == [1, 2, 3] and hooked == [(3, "failed")]
    # Exponential backoff with jitter: base * 2^(attempt-1) * [0.8, 1.2], so attempt 2 waits >= 4/3 of attempt 1.
    assert len(delays) == 2 and 0.24 <= delays[0] <= 0.36 and 0.48 <= delays[1] <= 0.72
    # The worker honours it: a retry never starts before its backoff (run_after) has passed. Only a lower bound:
    # scheduling latency on a loaded host adds to each gap unevenly, so comparing gaps with each other is flaky.
    gaps = [b[1] - a[1] for a, b in zip(calls, calls[1:])]
    assert all(g >= d - 0.02 for g, d in zip(gaps, delays)), (gaps, delays)


async def test_deadline_watchdog_finalizes_an_overrunning_handler():
    """A handler that ignores its deadline is cancelled DEADLINE_MARGIN_S after it and the kind's deadline hook
    finalizes the work; the task ends timed_out, never silently dropped."""
    from agentsearch.tasks import worker as W

    hooked = []

    async def hang(task):
        await asyncio.sleep(3600)

    async def on_deadline(task):
        hooked.append(task.id)

    q = f"t-{uuid.uuid4().hex[:8]}"
    async with db.system_conn() as conn:
        t = await queue.enqueue(conn, "test.hang", {}, queue=q, deadline_s=1.0)
    t0 = time.monotonic()
    async with Worker({"test.hang": Kind("test.hang", hang, on_deadline=on_deadline)}, {q: 1}, lease_s=5,
                      poll_s=0.1, fire_schedules=False):
        row = await queue.wait(t["id"], 30)
    took = time.monotonic() - t0
    assert row["state"] == "timed_out" and hooked == [str(t["id"])]
    assert 1.0 + W.DEADLINE_MARGIN_S - 0.5 <= took < 1.0 + W.DEADLINE_MARGIN_S + W.CANCEL_WAIT_S + 2


async def test_cancel_reaches_a_running_handler_through_notify():
    stopped = asyncio.Event()

    async def wait_for_cancel(task):
        task.on_cancel(stopped.set)
        await asyncio.wait_for(stopped.wait(), 30)
        return "stopped"

    q = f"t-{uuid.uuid4().hex[:8]}"
    async with db.system_conn() as conn:
        t = await queue.enqueue(conn, "test.cancel", {}, queue=q)
    async with Worker({"test.cancel": Kind("test.cancel", wait_for_cancel)}, {q: 1}, lease_s=30, poll_s=0.1,
                      fire_schedules=False):
        await until(lambda: sysq("SELECT 1 FROM task WHERE id = %s AND state = 'running'", t["id"]))
        t0 = time.monotonic()
        async with db.system_conn() as conn:
            await queue.request_cancel(conn, task_id=t["id"])
        row = await queue.wait(t["id"], 10)
    assert row["result"] == "stopped" and time.monotonic() - t0 < 2  # NOTIFY, not the 10 s heartbeat


# ---------------------------------------------------------------- agent runs


@pytest.fixture(scope="module")
async def gateway_and_api():
    """The gateway (slowed fake provider) and the API in-process, and no worker here: the subprocesses are it."""
    from agentsearch.api.app import create_app as create_api
    from agentsearch.llm.gateway import create_app as create_gateway

    from .test_agent_runs import SwitchableFake, _serve

    provider = SwitchableFake()
    gw_server, gw_task, gw_url = await _serve(create_gateway(provider))
    old_gw = settings().llm_gateway_url
    settings().llm_gateway_url = gw_url
    api_server, api_task, api_url = await _serve(create_api())
    yield {"api": api_url, "gateway": gw_url, "provider": provider}
    for s in (api_server, gw_server):
        s.should_exit = True
    await asyncio.gather(api_task, gw_task, return_exceptions=True)
    settings().llm_gateway_url = old_gw


@pytest.fixture
async def chat_world(gateway_and_api, tenant_factory):
    t = await tenant_factory("alice@acme.test", ["eng"])
    await set_budget(t["tenant"], f"user:{t['user_id']}", 5.0)
    cid = await seed_connector(t["tenant_id"])
    await seed_doc(t["tenant_id"], cid, "public.md", "Revenue summary",
                   "Quarterly revenue was 12 million dollars in Q3, up from 10 million in Q2.", ["public"])
    gateway_and_api["provider"].delay = 0.15  # each streamed event: a run takes seconds, so it can be killed
    async with httpx.AsyncClient(base_url=gateway_and_api["api"], timeout=60,
                                 headers={"Authorization": f"Bearer {t['api_key']}"}) as http:
        yield {**t, **gateway_and_api, "http": http}
    gateway_and_api["provider"].delay = 0.0
    await purge_tenant_index(t["tenant_id"])


async def _start_chat(w) -> str:
    sid = (await w["http"].post("/v1/chat/sessions", json={"title": "t"})).json()["id"]
    r = await w["http"].post(f"/v1/chat/sessions/{sid}/messages",
                             json={"message": "What was quarterly revenue?", "tier": "base", "mode": "research"})
    assert r.status_code == 202, r.text
    return r.json()["run_id"]


async def _run_task(run_id) -> dict:
    return (await sysq("SELECT * FROM task WHERE idempotency_key = %s", f"run:{run_id}"))[0]


async def _finished_run_task(run_id) -> dict:
    """The run's task once terminal. The handler commits the run's final status first and the worker records the
    task's state in a later transaction, so a test that saw the run finish may still see the task running."""
    return await queue.wait((await _run_task(run_id))["id"], 30)


async def _killed_mid_second_step(w, spawn) -> tuple[str, Proc]:
    """Start a chat run on worker A and SIGKILL A while the run's second LLM call is streaming (after the
    checkpoint of the completed search step)."""
    a = await spawn("A", "agent:2", AS_LLM_GATEWAY_URL=w["gateway"])
    run_id = await _start_chat(w)

    async def streaming_step2():
        cp = (await _run_task(run_id))["checkpoint"] or {}
        if cp.get("step") != 1:
            return False
        evs = await runlog.read(UUID(w["tenant_id"]), run_id)
        return any(e.type == "delta" and e.data.get("step") == 2 for e in evs)

    await until(streaming_step2, 60, what="the run's second LLM step")
    a.kill9()
    return run_id, a


async def _wait_run(w, run_id, timeout_s=60) -> dict:
    async def done():
        r = (await w["http"].get(f"/v1/runs/{run_id}")).json()
        return r if r["status"] in ("completed", "failed", "cancelled") else None
    return await until(done, timeout_s, 0.25, f"run {run_id} to finish")


async def _budget_and_events(w, run_id) -> tuple[list, float, list]:
    async with db.tenant_conn(w["tenant_id"]) as conn:
        res = await (await conn.execute("SELECT status FROM budget_reservation WHERE run_id = %s",
                                        (run_id,))).fetchall()
        b = await (await conn.execute("SELECT reserved_usd FROM budget WHERE scope = %s",
                                      (f"user:{w['user_id']}",))).fetchone()
    evs = await runlog.read(UUID(w["tenant_id"]), run_id)
    return [r["status"] for r in res], float(b["reserved_usd"]), evs


async def test_kill9_mid_chat_run_resumes_from_checkpoint(chat_world, spawn):
    w = chat_world
    run_id, _ = await _killed_mid_second_step(w, spawn)
    await spawn("B", "agent:2", AS_LLM_GATEWAY_URL=w["gateway"])
    run = await _wait_run(w, run_id)
    assert run["status"] == "completed" and run["output"]["answer"]
    t = await _finished_run_task(run_id)
    assert t["state"] == "completed" and t["attempts"] == 2
    res, reserved, evs = await _budget_and_events(w, run_id)
    assert len(res) == 1 and res[0] == "settled" and reserved == 0  # one reservation, reused by the resume
    assert [e.type for e in evs].count("final") == 1 and not any(e.type == "error" for e in evs)
    steps = {e.data.get("step") for e in evs if e.type == "delta"}
    assert {2, 3} <= steps  # step 2 died with A part-way; B resumed after the search step as step 3
    tools = [e for e in evs if e.type == "tool_result" and not e.data.get("instant")]  # not the API's step-0 search
    assert len(tools) == 1  # the completed search step was not repeated


async def test_kill9_mid_run_past_deadline_is_finalized_timed_out(chat_world, spawn):
    w = chat_world
    run_id, _ = await _killed_mid_second_step(w, spawn)
    async with db.system_conn() as conn:  # the run's deadline passes while no worker holds it
        await conn.execute("UPDATE task SET deadline_at = now() + interval '1 second' WHERE idempotency_key = %s",
                           (f"run:{run_id}",))
    await asyncio.sleep(1.5)
    await spawn("B", "agent:2", AS_LLM_GATEWAY_URL=w["gateway"])
    run = await _wait_run(w, run_id, 30)
    assert run["status"] == "failed" and run["error"]["code"] == "timed_out"
    assert run["output"]["answer"]  # the partial answer A streamed in its last step is kept
    t = await _finished_run_task(run_id)
    assert t["state"] == "timed_out" and t["attempts"] == 2
    res, reserved, evs = await _budget_and_events(w, run_id)
    assert res == ["released"] and reserved == 0
    terminal = [e for e in evs if e.type in ("final", "error")]
    assert len(terminal) == 1 and terminal[0].data["error"]["code"] == "timed_out"


# ---------------------------------------------------------------- connector sync


async def test_kill9_mid_sync_resumes_after_the_last_batch(tenant_factory, tmp_path, spawn):
    t = await tenant_factory()
    tid = t["tenant_id"]
    src = tmp_path / "src"
    src.mkdir()
    for i in range(45):
        (src / f"d{i:02}.txt").write_text(f"document number {i} about the topic of item {i}")
    await allow_file_roots(tid, src)
    cid = str(uuid.uuid4())
    async with db.tenant_conn(tid) as conn:
        await conn.execute(
            "INSERT INTO connector (id, tenant_id, kind, name, config) VALUES (%s, %s, 'files', 'f', %s::jsonb)",
            (cid, tid, json.dumps({"root": str(src)})))
    env = {"HARNESS_SYNC_DELAY_S": "1.0", "HARNESS_MAX_RECORDS": "10"}  # 5 batches, 1 s each before reading
    a = await spawn("A", "ingest:1", **env)
    from agentsearch.workflows import connector_sync as cs
    task_id = await cs.start_sync(tid, cid)

    async def two_batches():
        cp = (await sysq("SELECT checkpoint FROM task WHERE id = %s", task_id))[0]["checkpoint"] or {}
        return (cp.get("batches") or 0) >= 2

    await until(two_batches, 120, what="two committed batches")
    a.kill9()
    await spawn("B", "ingest:1", **env)
    row = await queue.wait(task_id, 120)
    assert row["state"] == "completed" and row["attempts"] == 2
    assert row["result"]["status"] == "completed" and row["result"]["upserted"] == 45
    async with db.tenant_conn(tid) as conn:
        docs = await (await conn.execute("SELECT version FROM document WHERE NOT deleted")).fetchall()
        runs = await (await conn.execute("SELECT status, docs_upserted FROM sync_run")).fetchall()
    assert len(docs) == 45 and {d["version"] for d in docs} == {1}  # nothing processed twice
    assert [(r["status"], r["docs_upserted"]) for r in runs] == [("completed", 45)]  # one sync run, not two


# ---------------------------------------------------------------- schedules


# The tests make schedules due by setting next_fire_at; the cron itself must not come due again while a test runs,
# or a legitimate later fire (a new fire time, a new key) shows up as an extra task. With `* * * * *` a test that
# crossed a minute boundary (likely on a loaded host) saw exactly that. A yearly cron only recurs on Jan 1.
TEST_CRON = "0 0 1 1 *"


async def _make_schedules(prefix: str, n: int, sleep_s: float = 0.0) -> list[str]:
    ids = [f"{prefix}-{i:02}" for i in range(n)]
    async with db.system_conn() as conn:
        for sid in ids:
            await schedules.upsert(conn, sid, "test.effect", TEST_CRON, {"sleep_s": sleep_s})
    return ids


async def _drop_schedules(prefix: str) -> None:
    async with db.system_conn() as conn:
        await conn.execute("DELETE FROM task_schedule WHERE id LIKE %s", (prefix + "%",))
        await conn.execute("DELETE FROM task WHERE idempotency_key LIKE %s", (f"sched:{prefix}%",))


async def test_kill9_mid_schedule_fire_runs_once(spawn):
    prefix = f"test-k9-{uuid.uuid4().hex[:6]}"
    try:
        [sid] = await _make_schedules(prefix, 1, sleep_s=4)
        async with db.system_conn() as conn:
            fire_at = (await (await conn.execute(
                "UPDATE task_schedule SET next_fire_at = now() - interval '1 second' WHERE id = %s"
                " RETURNING next_fire_at", (sid,))).fetchone())["next_fire_at"]
        a = await spawn("A", "testq:1", HARNESS_FIRE_KINDS="test.effect")

        async def fired_and_started():
            rows = await sysq("SELECT id FROM task WHERE idempotency_key LIKE %s", f"sched:{sid}:%")
            return rows and await effects(rows[0]["id"]) and rows[0]["id"]

        task_id = await until(fired_and_started, 30, what="the fire to start on A")
        a.kill9()
        await spawn("B", "testq:1", HARNESS_FIRE_KINDS="test.effect")
        row = await queue.wait(task_id, 30)
        assert row["state"] == "completed" and row["attempts"] == 2
        fires = await sysq("SELECT id, idempotency_key FROM task WHERE idempotency_key LIKE %s", f"sched:{sid}:%")
        # B did not fire it again, and the fire's identity is the scheduled fire time (not the time it ran)
        assert [(f["id"], f["idempotency_key"]) for f in fires] == [(task_id, schedules.fire_key(sid, fire_at))]
        assert [e for e in await effects(task_id) if e[2] == "done"] == [(2, "B", "done")]
        s = (await sysq("SELECT * FROM task_schedule WHERE id = %s", sid))[0]
        assert s["last_task_id"] == task_id and s["last_fired_at"] == fire_at
        assert s["next_fire_at"] == cron.next_fire(TEST_CRON, fire_at)  # advanced to the next cron time, once
    finally:
        await _drop_schedules(prefix)


async def test_two_workers_fire_each_schedule_exactly_once(spawn, tmp_path):
    prefix = f"test-x1-{uuid.uuid4().hex[:6]}"
    n, rounds = 20, 5
    try:
        ids = await _make_schedules(prefix, n)
        await spawn("A", "testq:4", HARNESS_FIRE_KINDS="test.effect")
        await spawn("B", "testq:4", HARNESS_FIRE_KINDS="test.effect")
        for r in range(rounds):
            async with db.system_conn() as conn:  # every schedule due at once, at a distinct fire time per round
                await conn.execute(
                    "UPDATE task_schedule SET next_fire_at = timestamptz '2001-01-01 00:00Z' + make_interval(mins => %s)"
                    " WHERE id LIKE %s", (r, prefix + "%"))

            async def all_fired():
                rows = await sysq("SELECT count(*) AS n FROM task_schedule WHERE id LIKE %s AND next_fire_at < now()",
                                  prefix + "%")
                return rows[0]["n"] == 0

            await until(all_fired, 30, what=f"round {r} to fire")
        tasks = await sysq("SELECT id, idempotency_key, state, worker_id FROM task WHERE idempotency_key LIKE %s",
                           f"sched:{prefix}%")
        keys = [t["idempotency_key"] for t in tasks]
        assert len(keys) == n * rounds and len(set(keys)) == n * rounds  # every (schedule, fire) once, no extra
        for sid in ids:
            assert sum(1 for k in keys if k.startswith(f"sched:{sid}:")) == rounds

        async def all_done():
            rows = await sysq("SELECT count(*) AS n FROM task WHERE idempotency_key LIKE %s AND state = 'completed'",
                              f"sched:{prefix}%")
            return rows[0]["n"] == n * rounds

        await until(all_done, 60, what="every fire to run")
        done = await sysq("""SELECT e.task_id, count(*) AS n FROM test_task_effect e JOIN task t ON t.id = e.task_id
                             WHERE t.idempotency_key LIKE %s AND e.phase = 'done' GROUP BY e.task_id""",
                          f"sched:{prefix}%")
        assert len(done) == n * rounds and all(d["n"] == 1 for d in done)
        by = {t["worker_id"] for t in await sysq(
            "SELECT worker_id FROM task WHERE idempotency_key LIKE %s", f"sched:{prefix}%")}
        assert by <= {"A", "B"}
        fired = {name: sum(1 for line in (tmp_path / f"worker-{name}.log").read_text().splitlines()
                           if f"schedule {prefix}" in line and " fired for " in line) for name in ("A", "B")}
        print(f"\nfires by worker: {fired}")
        assert sum(fired.values()) == n * rounds  # the two workers' fires add up: none fired twice
    finally:
        await _drop_schedules(prefix)


async def test_concurrent_firing_never_duplicates():
    """Eight concurrent firers (separate connections, small batches so they interleave) over 60 due schedules:
    every schedule fires once."""
    prefix = f"test-cf-{uuid.uuid4().hex[:6]}"
    try:
        await _make_schedules(prefix, 60)
        async with db.system_conn() as conn:
            await conn.execute("UPDATE task_schedule SET next_fire_at = now() - interval '1 minute' WHERE id LIKE %s",
                               (prefix + "%",))

        def opts(kind, payload):
            return {"queue": f"nobody-{prefix}"}  # nothing runs them

        async def firer():
            out = []
            for _ in range(20):
                out += [f for f in await schedules.fire_due(opts, limit=3, kinds=["test.effect"])
                        if f["schedule_id"].startswith(prefix)]
            return out

        results = await asyncio.gather(*(firer() for _ in range(8)))
        fired = [f["schedule_id"] for r in results for f in r]
        assert sorted(fired) == sorted(f"{prefix}-{i:02}" for i in range(60))
        assert sum(1 for r in results if r) >= 2  # several firers really took part
        rows = await sysq("SELECT count(*) AS n FROM task WHERE idempotency_key LIKE %s", f"sched:{prefix}%")
        assert rows[0]["n"] == 60
    finally:
        await _drop_schedules(prefix)
