"""Task table operations (SQL only; the worker loop is in tasks/worker.py).

Lifecycle: queued -> running (claimed: attempts += 1, lease) -> completed | failed | cancelled | timed_out.
A running task whose lease expired goes back to queued (sweep); the next claim decides what to run:
the handler (retry), the kind's deadline hook (past deadline_at) or its failure hook (attempts exhausted).
Every write by a worker is fenced by (id, attempts): a worker that lost its lease cannot complete the row.
"""
import json
import random
import socket
import uuid
from datetime import datetime, timedelta
from typing import Any

from agentsearch import db

TERMINAL = ("completed", "failed", "cancelled", "timed_out")
LIVE = ("queued", "running")
WAKE_CHANNEL = "as_task_wake"  # payload: queue name
CANCEL_CHANNEL = "as_task_cancel"  # payload: task id
# Default queue per kind. Workers run a pool per queue (AS_WORKER_QUEUES), so a burst of syncs cannot take the
# slots chat runs need.
QUEUES = {"run.chat": "agent", "run.research": "agent", "sync": "ingest", "reaper": "system",
          "alerts": "system", "audit_retention": "system", "erasure": "system", "retention": "system",
          "audit_anchor": "system", "siem_export": "system"}
BACKOFF_BASE_S = 2.0
BACKOFF_MAX_S = 60.0


class AlreadyActive(Exception):
    """Another task with the same singleton key is queued or running."""

    def __init__(self, task: dict[str, Any]):
        super().__init__(f"task {task['id']} ({task['kind']}) is already {task['state']}")
        self.task = task


class LeaseLost(Exception):
    """This worker no longer owns the task (lease expired and was swept, or the row is gone)."""


def worker_identity() -> str:
    return f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"


def backoff_s(attempt: int) -> float:
    d = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** max(0, attempt - 1))
    return d * (0.8 + 0.4 * random.random())


async def enqueue(conn, kind: str, payload: dict[str, Any] | None = None, *, tenant_id: Any = None,
                  queue: str | None = None, idempotency_key: str | None = None, singleton_key: str | None = None,
                  deadline_at: datetime | None = None, deadline_s: float | None = None, priority: int = 0,
                  max_attempts: int = 3, run_after: datetime | None = None) -> dict[str, Any]:
    """Insert a task in the caller's transaction (tenant_conn for tenant tasks, system_conn for system ones) and
    wake the workers on commit. Same idempotency_key again -> the existing task. A live task with the same
    singleton_key -> AlreadyActive."""
    row = await (await conn.execute(
        """INSERT INTO task (tenant_id, kind, queue, payload, idempotency_key, singleton_key, deadline_at,
                             priority, max_attempts, run_after)
           VALUES (%s, %s, %s, %s::jsonb, %s, %s,
                   COALESCE(%s, now() + make_interval(secs => %s)), %s, %s, COALESCE(%s, now()))
           ON CONFLICT DO NOTHING RETURNING *""",
        (str(tenant_id) if tenant_id else None, kind, queue or QUEUES.get(kind, "default"),
         json.dumps(payload or {}), idempotency_key, singleton_key, deadline_at, deadline_s, priority,
         max_attempts, run_after))).fetchone()
    if row is not None:
        await conn.execute("SELECT pg_notify(%s, %s)", (WAKE_CHANNEL, row["queue"]))
        return row
    if idempotency_key:
        row = await (await conn.execute("SELECT * FROM task WHERE idempotency_key = %s",
                                        (idempotency_key,))).fetchone()
        if row is not None:
            return row
    if singleton_key:
        row = await (await conn.execute(
            "SELECT * FROM task WHERE singleton_key = %s AND state IN ('queued', 'running')",
            (singleton_key,))).fetchone()
        if row is not None:
            raise AlreadyActive(row)
    raise RuntimeError(f"could not enqueue {kind}: conflicting task not visible")


async def get(conn, task_id: Any) -> dict[str, Any] | None:
    return await (await conn.execute("SELECT * FROM task WHERE id = %s", (str(task_id),))).fetchone()


async def by_key(conn, idempotency_key: str) -> dict[str, Any] | None:
    return await (await conn.execute("SELECT * FROM task WHERE idempotency_key = %s",
                                     (idempotency_key,))).fetchone()


async def active(conn, singleton_key: str) -> dict[str, Any] | None:
    return await (await conn.execute(
        "SELECT * FROM task WHERE singleton_key = %s AND state IN ('queued', 'running')",
        (singleton_key,))).fetchone()


async def request_cancel(conn, *, task_id: Any = None, idempotency_key: str | None = None,
                         singleton_key: str | None = None) -> dict[str, Any] | None:
    """Ask a live task to stop (its handler decides how: a run finalizes as cancelled). -> the task, or None if
    no live task matched."""
    where, arg = (("id = %s", str(task_id)) if task_id else ("idempotency_key = %s", idempotency_key)
                  if idempotency_key else ("singleton_key = %s", singleton_key))
    row = await (await conn.execute(
        f"""UPDATE task SET cancel_requested_at = COALESCE(cancel_requested_at, now())
            WHERE {where} AND state IN ('queued', 'running') RETURNING *""", (arg,))).fetchone()
    if row is not None:
        await conn.execute("SELECT pg_notify(%s, %s)", (CANCEL_CHANNEL, str(row["id"])))
    return row


async def wait(task_id: Any, timeout_s: float = 120, poll_s: float = 0.1) -> dict[str, Any]:
    """Poll until the task is terminal (system role: tests, CLI). -> the row."""
    import asyncio

    loop = asyncio.get_running_loop()
    end = loop.time() + timeout_s
    while True:
        async with db.system_conn() as conn:
            row = await get(conn, task_id)
        if row is None:
            raise LookupError(f"task {task_id} not found")
        if row["state"] in TERMINAL:
            return row
        if loop.time() > end:
            raise TimeoutError(f"task {task_id} still {row['state']} after {timeout_s}s")
        await asyncio.sleep(poll_s)


# ---------------------------------------------------------------- worker side (system role)


async def claim(queue: str, n: int, worker_id: str, lease_s: float) -> list[dict[str, Any]]:
    if n <= 0:
        return []
    async with db.system_conn() as conn:
        return await (await conn.execute(
            """UPDATE task t SET state = 'running', attempts = t.attempts + 1, worker_id = %s,
                      lease_until = now() + make_interval(secs => %s), heartbeat_at = now(),
                      started_at = COALESCE(t.started_at, now())
               FROM (SELECT id FROM task WHERE state = 'queued' AND queue = %s AND run_after <= now()
                     ORDER BY priority DESC, run_after, created_at LIMIT %s FOR UPDATE SKIP LOCKED) c
               WHERE t.id = c.id RETURNING t.*, now() AS db_now""", (worker_id, lease_s, queue, n))).fetchall()


async def heartbeat(held: dict[str, int], lease_s: float) -> dict[str, dict[str, Any]]:
    """Renew the leases this worker holds ({task_id: attempts}). -> {task_id: {cancel_requested_at}} for the
    ones still held; a task missing from the result was lost."""
    if not held:
        return {}
    ids, atts = list(held), [held[i] for i in held]
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """UPDATE task t SET lease_until = now() + make_interval(secs => %s), heartbeat_at = now()
               FROM unnest(%s::uuid[], %s::int[]) AS m(id, att)
               WHERE t.id = m.id AND t.attempts = m.att AND t.state = 'running'
               RETURNING t.id, t.cancel_requested_at""", (lease_s, ids, atts))).fetchall()
    return {str(r["id"]): r for r in rows}


async def save_checkpoint(task_id: str, attempt: int, checkpoint: dict[str, Any]) -> None:
    async with db.system_conn() as conn:
        cur = await conn.execute(
            "UPDATE task SET checkpoint = %s::jsonb WHERE id = %s AND attempts = %s AND state = 'running'",
            (json.dumps(checkpoint), task_id, attempt))
        if cur.rowcount != 1:
            raise LeaseLost(task_id)


async def finish(task_id: str, attempt: int, state: str, *, result: Any = None, error: str | None = None) -> bool:
    """Terminal transition, fenced by attempt. -> False if this worker no longer held the task."""
    async with db.system_conn() as conn:
        cur = await conn.execute(
            """UPDATE task SET state = %s, result = %s::jsonb, error = %s, finished_at = now(), lease_until = NULL
               WHERE id = %s AND attempts = %s AND state = 'running'""",
            (state, json.dumps(result, default=str) if result is not None else None, error, task_id, attempt))
        return cur.rowcount == 1


async def retry_later(task_id: str, attempt: int, error: str, delay_s: float) -> bool:
    async with db.system_conn() as conn:
        cur = await conn.execute(
            """UPDATE task SET state = 'queued', error = %s, lease_until = NULL, worker_id = NULL,
                      run_after = now() + make_interval(secs => %s)
               WHERE id = %s AND attempts = %s AND state = 'running'""", (error[:500], delay_s, task_id, attempt))
        await conn.execute("SELECT pg_notify(%s, (SELECT queue FROM task WHERE id = %s))", (WAKE_CHANNEL, task_id))
        return cur.rowcount == 1


async def release(task_id: str, attempt: int) -> bool:
    """Give a task back without counting the attempt (graceful shutdown)."""
    async with db.system_conn() as conn:
        cur = await conn.execute(
            """UPDATE task SET state = 'queued', attempts = attempts - 1, lease_until = NULL, worker_id = NULL,
                      run_after = now()
               WHERE id = %s AND attempts = %s AND state = 'running'""", (task_id, attempt))
        await conn.execute("SELECT pg_notify(%s, (SELECT queue FROM task WHERE id = %s))", (WAKE_CHANNEL, task_id))
        return cur.rowcount == 1


async def sweep_expired(limit: int = 500) -> list[dict[str, Any]]:
    """Leases that ran out (the worker died or hung): back to queued, claimable at once. The next claim runs the
    handler again (resuming from the checkpoint), or the deadline / failure hook."""
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """UPDATE task t SET state = 'queued', lease_until = NULL, worker_id = NULL, run_after = now(),
                      error = 'lease expired (worker ' || COALESCE(t.worker_id, '?') || ')'
               FROM (SELECT id FROM task WHERE state = 'running' AND lease_until < now()
                     ORDER BY lease_until LIMIT %s FOR UPDATE SKIP LOCKED) e
               WHERE t.id = e.id RETURNING t.id, t.kind, t.queue, t.attempts""", (limit,))).fetchall()
        for q in {r["queue"] for r in rows}:
            await conn.execute("SELECT pg_notify(%s, %s)", (WAKE_CHANNEL, q))
    return rows


async def purge_finished(older_than_days: int = 14, limit: int = 5000) -> int:
    async with db.system_conn() as conn:
        cur = await conn.execute(
            """DELETE FROM task WHERE id IN (SELECT id FROM task WHERE state IN ('completed', 'failed', 'cancelled',
               'timed_out') AND finished_at < now() - make_interval(days => %s) LIMIT %s)""",
            (older_than_days, limit))
        return cur.rowcount


def deadline_from(created_at: datetime, total_s: float) -> datetime:
    return created_at + timedelta(seconds=total_s)
