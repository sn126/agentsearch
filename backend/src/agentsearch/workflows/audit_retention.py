"""Access-log retention: a daily schedule (task kind `audit_retention`) deletes rows
older than `audit_retention_days`. The delete runs as the system role: the application role cannot UPDATE or
DELETE the log.

Hash chain (migration 0051): per tenant, retention deletes a PREFIX of the chain, oldest seq first, up to
the newest row older than the window, so the surviving rows stay contiguous from the pruned anchor that the
AFTER DELETE trigger advances (`at` and `seq` can disagree by the length of a transaction; seq wins)."""
from agentsearch import db
from agentsearch.config import settings
from agentsearch.tasks import schedules
from agentsearch.tasks.worker import Kind

SCHEDULE_ID = "audit-retention"
CRON = "17 3 * * *"  # daily, 03:17 UTC
BATCH = 10_000


async def purge_access_log(retention_days: int | None = None) -> int:
    """Delete each tenant's access_log rows up to its newest row older than the retention window, in seq order and
    batches. Returns the number deleted."""
    days = settings().audit_retention_days if retention_days is None else retention_days
    async with db.system_conn() as conn:
        upto = await (await conn.execute(
            "SELECT tenant_id, max(seq) AS seq FROM access_log WHERE at < now() - make_interval(days => %s) "
            "GROUP BY tenant_id", (days,))).fetchall()
    total = 0
    for t in upto:
        while True:
            async with db.system_conn() as conn:
                cur = await conn.execute(
                    "DELETE FROM access_log WHERE id IN (SELECT id FROM access_log WHERE tenant_id = %s AND seq <= %s "
                    "ORDER BY seq LIMIT %s)", (t["tenant_id"], t["seq"], BATCH))
                n = cur.rowcount
            total += n
            if n < BATCH:
                break
    return total


async def run_purge(task) -> int:
    return await purge_access_log()


async def ensure_schedule(schedule_id: str = SCHEDULE_ID, cron: str = CRON) -> None:
    """Create the daily schedule, or update it if it exists (idempotent; called when the worker starts)."""
    async with db.system_conn() as conn:
        await schedules.upsert(conn, schedule_id, "audit_retention", cron)


TASKS = [Kind("audit_retention", run_purge, queue="system", singleton=lambda p: "audit_retention")]
STARTUP = [ensure_schedule]
