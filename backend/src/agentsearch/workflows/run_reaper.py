"""Run reaper: the backstop that closes runs and sync runs nothing else will finish.

The task substrate already finalizes a run whose worker died (lease expiry -> resume, deadline hook, failure
hook). The reaper catches what is outside it: runs with no live task (started by Temporal before the cutover,
or whose task row was lost), runs far past their wall-clock budget, sync runs left `running`, and open budget
reservations of runs that already ended. It also deletes old finished task rows.

A schedule runs it every two minutes; the worker also enqueues one pass when it starts. A run in
`queued`/`running` is reaped (status `failed`, error `abandoned`) when it is older than its tier's wall-clock
budget plus a margin, or when it has no live task (a child run: when its parent is no longer running). Reaping
appends the terminal `error` event the UI waits for and releases the run's open budget reservations.

Discovery runs on the system connection (all tenants); every write runs on tenant_conn (RLS).
"""
import logging
from typing import Any
from uuid import UUID

from agentsearch import db, runlog
from agentsearch.config import settings
from agentsearch.llm.tiers import TIERS
from agentsearch.tasks import queue, schedules
from agentsearch.tasks.worker import Kind
from agentsearch.workflows.agent_base import total_wall_s

SCHEDULE_ID = "run-reaper"
CRON = "*/2 * * * *"
MARGIN_S = 120  # past the tier's wall-clock budget by this much, a run is certainly dead
GRACE_S = 60  # younger runs are never reaped
ORPHAN_RESERVATION_S = 3600  # an open reservation whose run row is gone
BATCH = 500
log = logging.getLogger("agentsearch.run_reaper")


def wall_limit_s(tier: str, escalate_to: str | None = None, child: bool = False) -> int:
    """The longest a run of this tier may legitimately take (its task deadline)."""
    if tier not in TIERS:
        return total_wall_s("pro", None)
    return total_wall_s(tier, "pro" if child else escalate_to)


async def release_reservations(tenant_id: UUID | str, run_id: UUID | str) -> int:
    """Release (settle as failure) every open reservation of a run. Idempotent. -> number released."""
    from agentsearch.llm import budget

    async with db.tenant_conn(tenant_id) as conn:
        rows = await (await conn.execute(
            "SELECT id FROM budget_reservation WHERE run_id = %s AND status = 'open'", (str(run_id),))).fetchall()
    for r in rows:
        await budget.settle(r["id"], "failure")
    return len(rows)


async def close_run(tenant_id: UUID | str, run_id: UUID | str, error: str = "abandoned", conn=None) -> bool:
    """Mark a queued/running run failed, clear it from its chat session, release its budget and append the
    terminal event. Pass `conn` to do the status change inside the caller's transaction (tenant_conn).
    -> True if this call closed the run (False: it had already ended)."""
    sql = ("UPDATE run SET status = 'failed', error = %s, finished_at = now() "
           "WHERE id = %s AND status IN ('queued', 'running') RETURNING session_id, output, basis, cost_usd")

    async def _claim(c) -> dict[str, Any] | None:
        row = await (await c.execute(sql, (error, str(run_id)))).fetchone()
        if row is not None and row["session_id"]:
            await c.execute("UPDATE chat_session SET active_run_id = NULL, updated_at = now() "
                            "WHERE id = %s AND active_run_id = %s", (row["session_id"], str(run_id)))
        return row

    if conn is not None:
        row = await _claim(conn)
    else:
        async with db.tenant_conn(tenant_id) as c:
            row = await _claim(c)
    if row is None:
        return False
    await release_reservations(tenant_id, run_id)
    type_, data = runlog.terminal_event("failed", row["output"], row["basis"], float(row["cost_usd"] or 0), error)
    await runlog.append_terminal(tenant_id, run_id, type_, data)
    return True


async def reap(tenant_id: UUID | str | None = None) -> dict[str, int]:
    """One reaper pass (all tenants, or one for tests). -> {runs, reservations, sync_runs}."""
    where, args = "", []
    if tenant_id is not None:
        where, args = " AND r.tenant_id = %s", [str(tenant_id)]
    async with db.system_conn() as conn:
        runs = await (await conn.execute(
            f"""SELECT r.id, r.tenant_id, r.tier, r.parent_run_id, r.input->>'escalate_to' AS escalate_to,
                       extract(epoch FROM now() - r.created_at) AS age_s,
                       CASE WHEN r.parent_run_id IS NOT NULL
                            THEN EXISTS (SELECT 1 FROM run pr WHERE pr.id = r.parent_run_id
                                         AND pr.status IN ('queued', 'running'))
                            ELSE EXISTS (SELECT 1 FROM task t WHERE t.idempotency_key = 'run:' || r.id::text
                                         AND t.state IN ('queued', 'running')) END AS live
                FROM run r WHERE r.status IN ('queued', 'running')
                  AND r.created_at < now() - make_interval(secs => %s){where}
                ORDER BY r.created_at LIMIT %s""", (GRACE_S, *args, BATCH))).fetchall()
    closed = 0
    for r in runs:
        limit = wall_limit_s(r["tier"], r["escalate_to"], child=r["parent_run_id"] is not None) + MARGIN_S
        if float(r["age_s"]) <= limit and r["live"]:
            continue
        try:
            if await close_run(r["tenant_id"], r["id"], "abandoned"):
                closed += 1
                log.info("reaped run %s (tenant %s, age %.0fs, live task %s)", r["id"], r["tenant_id"],
                         float(r["age_s"]), r["live"])
        except Exception:
            log.exception("reaping run %s failed", r["id"])
    released = await _release_orphans(tenant_id)
    syncs = await _close_orphan_syncs(tenant_id)
    if tenant_id is None:
        await queue.purge_finished(settings().task_retention_days)
    return {"runs": closed, "reservations": released, "sync_runs": syncs}


async def _close_orphan_syncs(tenant_id: UUID | str | None = None) -> int:
    """sync_run rows left `running` with no live sync task for their connector (worker gone for good, or a
    Temporal sync interrupted by the cutover). The connector's checkpoint is kept: the next sync resumes."""
    where, args = "", []
    if tenant_id is not None:
        where, args = " AND sr.tenant_id = %s", [str(tenant_id)]
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            f"""SELECT sr.id, sr.tenant_id FROM sync_run sr
                WHERE sr.status = 'running' AND sr.started_at < now() - make_interval(secs => %s){where}
                  AND NOT EXISTS (SELECT 1 FROM task t WHERE t.singleton_key = 'sync:' || sr.connector_id::text
                                  AND t.state IN ('queued', 'running'))
                ORDER BY sr.started_at LIMIT %s""", (GRACE_S, *args, BATCH))).fetchall()
    n = 0
    for r in rows:
        async with db.tenant_conn(r["tenant_id"]) as conn:
            cur = await conn.execute(
                """UPDATE sync_run SET status = 'failed', finished_at = now(),
                          errors = errors || '[{"source_id": null, "error": "sync interrupted (worker stopped)"}]'::jsonb
                   WHERE id = %s AND status = 'running'""", (r["id"],))
            n += cur.rowcount
    return n


async def _release_orphans(tenant_id: UUID | str | None = None) -> int:
    """Open reservations whose run already ended (e.g. closed by an older code path) or no longer exists."""
    from agentsearch.llm import budget

    where, args = "", []
    if tenant_id is not None:
        where, args = " AND br.tenant_id = %s", [str(tenant_id)]
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            f"""SELECT br.id FROM budget_reservation br LEFT JOIN run r ON r.id = br.run_id
                WHERE br.status = 'open'
                  AND ((r.id IS NOT NULL AND r.status IN ('completed', 'failed', 'cancelled')
                        AND br.created_at < now() - make_interval(secs => %s))
                    OR (r.id IS NULL AND br.created_at < now() - make_interval(secs => %s))){where}
                ORDER BY br.created_at LIMIT %s""", (GRACE_S, ORPHAN_RESERVATION_S, *args, BATCH))).fetchall()
    n = 0
    for row in rows:
        try:
            await budget.settle(row["id"], "failure")
            n += 1
        except Exception:
            log.exception("releasing reservation %s failed", row["id"])
    return n


async def run_reaper_task(task) -> dict:
    return await reap()


async def ensure_schedule() -> None:
    """Create or update the schedule (idempotent), then enqueue one pass now: the worker just (re)started, so
    runs it was executing when it went down are the likeliest to be stuck."""
    async with db.system_conn() as conn:
        await schedules.upsert(conn, SCHEDULE_ID, "reaper", CRON)
        try:
            await queue.enqueue(conn, "reaper", {}, singleton_key="reaper", max_attempts=2)
        except queue.AlreadyActive:
            pass


TASKS = [Kind("reaper", run_reaper_task, queue="system", singleton=lambda p: "reaper")]
STARTUP = [ensure_schedule]
