"""Cron schedules on the task table.

Each worker calls fire_due() every second or so. It locks due rows FOR UPDATE SKIP LOCKED, inserts one task per
row keyed `sched:<id>:<fire time>` and moves next_fire_at to the next cron time after now, all in one
transaction. So with N workers a fire happens exactly once: a row locked by one worker is skipped by the others,
and a fire that was committed cannot be inserted again (unique key). A worker killed mid-fire rolls back and the
next worker fires instead. Missed fires (all workers down) collapse into one fire, like Temporal's
overlap=SKIP / catch-up behaviour; a fire whose singleton task is still running is skipped.
"""
import json
import logging
from datetime import UTC, datetime
from typing import Any

from agentsearch import db
from agentsearch.tasks import cron, queue

log = logging.getLogger("agentsearch.tasks.schedules")


async def upsert(conn, schedule_id: str, kind: str, cron_expr: str, payload: dict[str, Any] | None = None, *,
                 tenant_id: Any = None, paused: bool = False) -> datetime:
    """Create or replace a schedule in the caller's transaction. The next fire time is recomputed only when the
    cron expression changes, so re-ensuring a schedule at every worker start does not delay it. Raises
    cron.CronError for a bad expression."""
    expr = cron.validate(cron_expr)
    nxt = cron.next_fire(expr)
    row = await (await conn.execute(
        """INSERT INTO task_schedule (id, tenant_id, kind, payload, cron, paused, next_fire_at)
           VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s)
           ON CONFLICT (id) DO UPDATE SET kind = EXCLUDED.kind, payload = EXCLUDED.payload, paused = EXCLUDED.paused,
             next_fire_at = CASE WHEN task_schedule.cron = EXCLUDED.cron THEN task_schedule.next_fire_at
                                 ELSE EXCLUDED.next_fire_at END,
             cron = EXCLUDED.cron, updated_at = now()
           RETURNING next_fire_at""",
        (schedule_id, str(tenant_id) if tenant_id else None, kind, json.dumps(payload or {}), expr, paused,
         nxt))).fetchone()
    return row["next_fire_at"]


async def delete(conn, schedule_id: str) -> None:
    await conn.execute("DELETE FROM task_schedule WHERE id = %s", (schedule_id,))


async def set_paused(conn, schedule_id: str, paused: bool) -> None:
    await conn.execute("UPDATE task_schedule SET paused = %s, updated_at = now() WHERE id = %s",
                       (paused, schedule_id))


async def get(conn, schedule_id: str) -> dict[str, Any] | None:
    return await (await conn.execute("SELECT * FROM task_schedule WHERE id = %s", (schedule_id,))).fetchone()


def fire_key(schedule_id: str, fire_at: datetime) -> str:
    return f"sched:{schedule_id}:{fire_at.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}"


async def fire_due(task_opts, limit: int = 100, kinds: list[str] | None = None) -> list[dict[str, Any]]:
    """Fire every due schedule once (only those of `kinds`, when given). `task_opts(kind, payload) -> dict` gives
    the enqueue options of the task a fire creates (queue, singleton_key, max_attempts). -> [{schedule_id,
    fire_at, task_id | None, skipped}]."""
    out: list[dict[str, Any]] = []
    async with db.system_conn() as conn:
        due = await (await conn.execute(
            """SELECT * FROM task_schedule WHERE NOT paused AND next_fire_at <= now()
                 AND (%s::text[] IS NULL OR kind = ANY(%s::text[]))
               ORDER BY next_fire_at LIMIT %s FOR UPDATE SKIP LOCKED""", (kinds, kinds, limit))).fetchall()
        for s in due:
            fire_at = s["next_fire_at"]
            try:
                nxt = cron.next_fire(s["cron"], max(fire_at, datetime.now(UTC)))
            except cron.CronError as e:  # stored before validation existed: park it
                log.warning("schedule %s has a bad cron %r: %s; pausing it", s["id"], s["cron"], e)
                await conn.execute("UPDATE task_schedule SET paused = true WHERE id = %s", (s["id"],))
                continue
            task_id, skipped = None, False
            async with conn.transaction():  # savepoint: a skipped fire must not undo the others
                try:
                    t = await queue.enqueue(conn, s["kind"], {**(s["payload"] or {}), "scheduled_at": fire_at.isoformat()},
                                            tenant_id=s["tenant_id"], idempotency_key=fire_key(s["id"], fire_at),
                                            **task_opts(s["kind"], s["payload"] or {}))
                    task_id = t["id"]
                except queue.AlreadyActive:
                    skipped = True  # overlap: the previous fire (or a manual run) is still going
            await conn.execute(
                """UPDATE task_schedule SET next_fire_at = %s, last_fired_at = %s,
                          last_task_id = COALESCE(%s, last_task_id) WHERE id = %s""",
                (nxt, fire_at, task_id, s["id"]))
            out.append({"schedule_id": s["id"], "fire_at": fire_at, "task_id": task_id, "skipped": skipped})
    return out
