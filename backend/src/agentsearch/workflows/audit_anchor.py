"""Daily audit-chain anchors: record each tenant's chain head in audit_anchor and log it, so a copy lives
outside the database (log shipping, the ee/ SIEM export). `agentsearch audit verify` checks the chain against them."""
import logging

from agentsearch import db
from agentsearch.tasks import schedules
from agentsearch.tasks.worker import Kind

log = logging.getLogger("agentsearch.audit.anchor")
SCHEDULE_ID = "audit-anchor"
CRON = "47 2 * * *"  # daily, 02:47 UTC (before retention at 03:17)


async def write_anchors() -> int:
    """One anchor per tenant whose head moved since its last anchor. Returns the number written."""
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "INSERT INTO audit_anchor (tenant_id, seq, entry_hash) "
            "SELECT h.tenant_id, h.seq, h.head_hash FROM audit_chain_head h WHERE h.seq > 0 AND NOT EXISTS ("
            "  SELECT 1 FROM audit_anchor a WHERE a.tenant_id = h.tenant_id AND a.seq = h.seq) "
            "RETURNING tenant_id, seq, entry_hash")).fetchall()
    for r in rows:
        log.info("audit_anchor tenant=%s seq=%s entry_hash=%s", r["tenant_id"], r["seq"], r["entry_hash"])
    return len(rows)


async def run_anchor(task) -> int:
    return await write_anchors()


async def ensure_schedule(schedule_id: str = SCHEDULE_ID, cron: str = CRON) -> None:
    async with db.system_conn() as conn:
        await schedules.upsert(conn, schedule_id, "audit_anchor", cron)


TASKS = [Kind("audit_anchor", run_anchor, queue="system", singleton=lambda p: "audit_anchor")]
STARTUP = [ensure_schedule]
