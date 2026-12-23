"""Worker task `siem_export` and its schedule. Wire-up: add "agentsearch.ee.siem.tasks" to the worker module list
and "siem_export": "system" to tasks/queue.py QUEUES."""
from agentsearch import db
from agentsearch.tasks import schedules
from agentsearch.tasks.worker import Kind

from .config import siem_settings
from .exporter import export_all

SCHEDULE_ID = "siem-export"


async def run_export(task) -> list[dict]:
    return await export_all()


async def ensure_schedule(schedule_id: str = SCHEDULE_ID, cron: str | None = None) -> None:
    """Create or update the schedule when at least one sink is configured (idempotent); otherwise do nothing."""
    cfg = siem_settings()
    if not cfg.sinks:
        return
    async with db.system_conn() as conn:
        await schedules.upsert(conn, schedule_id, "siem_export", cron or cfg.interval)


TASKS = [Kind("siem_export", run_export, queue="system", singleton=lambda p: "siem_export")]
STARTUP = [ensure_schedule]
