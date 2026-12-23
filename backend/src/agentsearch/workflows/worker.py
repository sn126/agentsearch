"""`python -m agentsearch.workflows.worker`: the task worker process (agentsearch/tasks/worker.py) with every task
kind of the product: agent runs, connector syncs, fact extraction, and the scheduled jobs (run reaper, alerts, audit retention).

Queues and pool sizes come from AS_WORKER_QUEUES (default `agent:16,ingest:2,system:2`); run several worker
processes or replicas for more capacity or to split queues across machines (AS_WORKER_QUEUES=ingest:4 on an
ingest box). Module STARTUP hooks run once at start (ensure schedules, reconcile connector schedules, one reaper
pass). SIGTERM: stop claiming, give running tasks a grace period, then hand them back for another worker.
"""
import asyncio
import logging
import signal

from agentsearch.tasks.worker import Worker, collect

MODULES = ["agentsearch.workflows.connector_sync", "agentsearch.workflows.runs",
           "agentsearch.workflows.audit_retention", "agentsearch.workflows.alerts",
           "agentsearch.workflows.run_reaper", "agentsearch.workflows.directory_sync",
           "agentsearch.lifecycle.pipeline", "agentsearch.lifecycle.retention", "agentsearch.workflows.audit_anchor",
           "agentsearch.facts.tasks"]
EE_MODULES = ["agentsearch.ee.siem.tasks"]  # commercial ee/ pack: loaded only when present
SHUTDOWN_GRACE_S = 20.0
log = logging.getLogger("agentsearch.worker")


def default_modules() -> list[str]:
    import importlib.util
    return MODULES + [m for m in EE_MODULES if importlib.util.find_spec(m.rsplit(".", 1)[0]) is not None]


def build_worker(modules: list[str] | None = None, **kw) -> Worker:
    kinds, _ = collect(modules or default_modules())
    return Worker(kinds, **kw)


async def run_startup(modules: list[str] | None = None) -> None:
    _, startup = collect(modules or default_modules())
    for fn in startup:
        try:
            await fn()
        except Exception:
            log.exception("startup hook %s.%s failed", fn.__module__, fn.__name__)


async def main() -> None:
    from agentsearch import tracing

    logging.basicConfig(level=logging.INFO)
    tracing.setup("agentsearch-worker")
    from agentsearch.db import rls_check
    await rls_check.check()  # refuse to run with a broken RLS setup
    await run_startup()
    worker = build_worker()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await worker.start()
    log.info("worker %s kinds: %s", worker.id, sorted(worker.kinds))
    await stop.wait()
    log.info("worker %s stopping", worker.id)
    await worker.shutdown(grace_s=SHUTDOWN_GRACE_S)


if __name__ == "__main__":
    asyncio.run(main())
