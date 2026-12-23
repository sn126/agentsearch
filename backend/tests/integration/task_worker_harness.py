"""A real task worker process for the kill -9 tests (test_task_substrate.py). Not collected by pytest.

    python task_worker_harness.py <name>

Env: the usual AS_* settings (AS_TASK_LEASE_S, AS_WORKER_QUEUES, AS_LLM_GATEWAY_URL, ...) plus
  HARNESS_FIRE_KINDS   comma-separated schedule kinds this worker fires ("" = fire none)
  HARNESS_SYNC_DELAY_S seconds each connector read (one batch) is slowed by, so a sync can be killed mid-way
  HARNESS_MAX_RECORDS  files per sync batch
  HARNESS_FAKE_DIRECTORY  path of a JSON file: directory_sync reads this fake directory (fake_directory.py) instead
                       of Google/Graph; HARNESS_DIR_DELAY_S slows each page; every page read is logged to <path>.calls

Besides the product's kinds it registers `test.effect` (queue testq): records each start and each completion in
table test_task_effect, sleeping payload.sleep_s in between, so a test can count executions per task.
"""
import asyncio
import logging
import os
import sys

from agentsearch import db
from agentsearch.tasks.worker import Kind, Worker, collect

EFFECT_DDL = """CREATE TABLE IF NOT EXISTS test_task_effect (
  task_id uuid NOT NULL, attempt int NOT NULL, worker text NOT NULL, phase text NOT NULL,
  at timestamptz NOT NULL DEFAULT clock_timestamp())"""


async def effect(task) -> dict:
    name = os.environ.get("HARNESS_NAME", "?")
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO test_task_effect (task_id, attempt, worker, phase) VALUES (%s, %s, %s, 'start')",
                           (task.id, task.attempt, name))
    await asyncio.sleep(float(task.payload.get("sleep_s", 0)))
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO test_task_effect (task_id, attempt, worker, phase) VALUES (%s, %s, %s, 'done')",
                           (task.id, task.attempt, name))
    return {"worker": name, "attempt": task.attempt}


async def main(name: str) -> None:
    logging.basicConfig(level=logging.INFO, format=f"%(asctime)s {name} %(levelname)s %(name)s: %(message)s")
    os.environ["HARNESS_NAME"] = name
    from agentsearch.workflows import connector_sync as cs
    from agentsearch.workflows.worker import MODULES

    delay = float(os.environ.get("HARNESS_SYNC_DELAY_S") or 0)
    if delay:
        real = cs.run_op

        async def slow(*a, **k):
            await asyncio.sleep(delay)
            return await real(*a, **k)

        cs.run_op = slow
    if os.environ.get("HARNESS_MAX_RECORDS"):
        cs.MAX_RECORDS = int(os.environ["HARNESS_MAX_RECORDS"])
    if os.environ.get("HARNESS_FAKE_DIRECTORY"):
        from pathlib import Path

        from fake_directory import opener  # the script's directory is on sys.path

        from agentsearch.workflows import directory_sync as ds
        path = Path(os.environ["HARNESS_FAKE_DIRECTORY"])
        ds.OPEN_SOURCE = opener(path, delay_s=float(os.environ.get("HARNESS_DIR_DELAY_S") or 0),
                                calls=Path(f"{path}.calls"))
    async with db.system_conn() as conn:
        await conn.execute(EFFECT_DDL)
    kinds, _ = collect(MODULES)
    kinds["test.effect"] = Kind("test.effect", effect, queue="testq", singleton=lambda p: p.get("singleton"))
    fk = os.environ.get("HARNESS_FIRE_KINDS", "")
    w = Worker(kinds, fire_schedules=bool(fk), fire_kinds=[k for k in fk.split(",") if k] or None, worker_id=name)
    await w.start()
    print("READY", flush=True)
    await asyncio.gather(*w._loops)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
