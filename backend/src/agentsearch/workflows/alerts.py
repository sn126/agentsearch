"""Alert evaluation: a schedule runs `alerts.evaluate_and_notify` every five minutes (task kind `alerts`); the
worker creates or updates the schedule at start."""
from agentsearch import alerts, db
from agentsearch.tasks import schedules
from agentsearch.tasks.worker import Kind

SCHEDULE_ID = "alerts"
CRON = "*/5 * * * *"


async def evaluate_alerts(task=None) -> dict:
    """Run every alert rule, store the state and notify on changes. Returns the summary."""
    return await alerts.evaluate_and_notify()


async def ensure_schedule(schedule_id: str = SCHEDULE_ID, cron: str = CRON) -> None:
    """Create the schedule, or update it if it exists (idempotent; called when the worker starts)."""
    async with db.system_conn() as conn:
        await schedules.upsert(conn, schedule_id, "alerts", cron)


TASKS = [Kind("alerts", evaluate_alerts, queue="system", singleton=lambda p: "alerts")]
STARTUP = [ensure_schedule]
