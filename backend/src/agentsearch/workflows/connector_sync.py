"""Connector sync as task `sync` (queue `ingest`), at most one per connector (singleton key
`sync:<connector_id>`): begin_sync -> [fetch_batch -> process_batch -> progress_sync]* -> finish_sync.

process_batch persists the connector's checkpoint, and the task saves its counters after every batch, so a sync
whose worker died resumes after its last processed batch on another worker. Schedules are rows in
task_schedule (`sync:<connector_id>`); a fire while a sync is running is skipped (overlap policy SKIP).
"""
import asyncio
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field, fields

from agentsearch import db, oauth_broker, objstore, tracing
from agentsearch.config import settings
from agentsearch.connectors import roots, service
from agentsearch.connectors.runner import run_op
from agentsearch.ingest import writer
from agentsearch.tasks import activity, queue, schedules
from agentsearch.tasks.activity import ActivityError, ApplicationError
from agentsearch.tasks.worker import Kind, Outcome

log = logging.getLogger("agentsearch.sync")
MAX_RECORDS = 20  # files fetched (downloaded + extracted) per batch; unchanged files are listed, not counted
PROCESS_ATTEMPTS = 3
NON_RETRYABLE = ("ConnectorNotFound", "RootNotAllowed", "ReauthRequired")
SYNC_MAX_ATTEMPTS = 3  # task attempts (worker deaths) before the sync is closed as failed
MAX_SKIPPED_FILES = 200  # per sync run; the reason counts are complete


class SyncAlreadyRunning(RuntimeError):
    pass


class ConnectorNotFound(LookupError):
    pass


@dataclass
class SyncInput:
    tenant_id: str
    connector_id: str
    run_id: str | None = None
    kind: str | None = None
    checkpoint: dict | None = None
    upserted: int = 0
    skipped: int = 0
    deleted: int = 0
    errors: list[dict] = field(default_factory=list)
    batches: int = 0
    unchanged: int = 0
    skip_reasons: dict[str, int] = field(default_factory=dict)
    skipped_files: list[dict] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)

    def add_stats(self, d: dict) -> None:
        for k, v in (d or {}).items():
            if isinstance(v, int):
                self.stats[k] = self.stats.get(k, 0) + v

    def skipped_json(self) -> dict:
        return {"reasons": self.skip_reasons, "files": self.skipped_files}


def workflow_id_for(connector_id: str) -> str:
    """The singleton key of a connector's sync task."""
    return f"sync:{connector_id}"


def _from_checkpoint(cp: dict) -> "SyncInput":
    names = {f.name for f in fields(SyncInput)}
    return SyncInput(**{k: v for k, v in cp.items() if k in names})


# ---------------------------------------------------------------- activities


@activity.defn(name="begin_sync")
async def begin_sync(tenant_id: str, connector_id: str) -> dict:
    wf_id = f"task:{activity.info().task_id}" if activity.in_activity() else "task:?"  # its task (run reaper)
    async with db.tenant_conn(tenant_id) as conn:
        c = await (await conn.execute(
            "SELECT kind, checkpoint FROM connector WHERE id = %s AND status <> 'deleted'",
            (connector_id,))).fetchone()
        if c is None:
            raise ConnectorNotFound(connector_id)
        row = await (await conn.execute(
            "INSERT INTO sync_run (tenant_id, connector_id, workflow_id) VALUES (%s, %s, %s) RETURNING id",
            (tenant_id, connector_id, wf_id))).fetchone()
    return {"run_id": str(row["id"]), "kind": c["kind"], "checkpoint": c["checkpoint"]}


@activity.defn(name="fetch_batch")
async def fetch_batch(tenant_id: str, connector_id: str, checkpoint: dict | None) -> dict:
    async with db.tenant_conn(tenant_id) as conn:
        c = await (await conn.execute(
            "SELECT c.id, c.kind, c.name, c.config, t.name AS workspace, t.allowed_file_roots FROM connector c "
            "JOIN tenant t ON t.id = c.tenant_id WHERE c.id = %s AND c.status <> 'deleted'",
            (connector_id,))).fetchone()
    if c is None:
        raise ConnectorNotFound(connector_id)
    try:  # re-check the root on every batch; the connector process gets only the validated, resolved path
        config = roots.validate_config(c["kind"], c["config"], c["workspace"], list(c["allowed_file_roots"]))
    except roots.RootNotAllowed as e:
        raise ApplicationError(f"root_not_allowed: {e}", type="RootNotAllowed", non_retryable=True) from None
    try:  # secrets decrypted, an OAuth grant exchanged for an access token (never the refresh token)
        config = await service.runtime_config(tenant_id, c, config)
    except oauth_broker.ReauthRequired as e:
        raise ApplicationError(f"needs_reauth: {e.message}", type="ReauthRequired", non_retryable=True) from None

    async def beat():
        while True:
            activity.heartbeat("reading")
            await asyncio.sleep(10)

    manifest = await writer.known_revisions(tenant_id, connector_id)
    lines: list[str] = []
    cps: list[dict] = []
    skips = manifest["skips"]

    def on_record(r: dict) -> None:
        t = r.get("type")
        if t == "checkpoint":
            cps.append(r)
            return
        if t == "unchanged" and r.get("source_id") in skips:
            # a file skipped earlier at this same revision: report it again without downloading it
            r = {"type": "skip", **skips[r["source_id"]], "source_id": r["source_id"], "revision": r.get("revision")}
        elif t not in ("record", "delete", "skip", "unchanged", "acl", "principal"):
            return
        lines.append(json.dumps(r) + "\n")

    hb = asyncio.create_task(beat())
    t0 = time.monotonic()
    try:
        with tracing.span("connector.fetch_batch", **{"agentsearch.connector.id": connector_id,
                                                      "agentsearch.connector.kind": c["kind"]}) as sp:
            await run_op(c["kind"], "read", {"config": config, "checkpoint": checkpoint, "max_records": MAX_RECORDS,
                                             "known": manifest["revisions"]}, on_record=on_record)
            sp.set_attribute("agentsearch.batch.records", len(lines))
    finally:
        hb.cancel()
    if len(cps) != 1:
        raise RuntimeError(f"connector emitted {len(cps)} checkpoint records, expected 1")
    ref = f"batches/{tenant_id}/{connector_id}/{uuid.uuid4()}.ndjson"
    await asyncio.to_thread(objstore.put_text, ref, "".join(lines))
    stats = {k: int(v) for k, v in (cps[0].get("stats") or {}).items() if isinstance(v, int)}
    stats["fetch_ms"] = int((time.monotonic() - t0) * 1000)
    return {"batch_ref": ref, "checkpoint": cps[0]["checkpoint"], "done": bool(cps[0]["done"]), "n": len(lines),
            "stats": stats}


def settle(res: dict, attempt: int, max_attempts: int = 3) -> dict:
    """Decide a processed batch: a document that failed while others in the batch succeeded is poisoned, not a
    systemic failure; it is recorded as skipped (reason `index_failed`) and the batch completes. When every document
    with work failed (TEI or Postgres down), raise so the batch is retried and, after the last attempt, the sync
    fails with the checkpoint not advanced. A lone failing document is retried, then skipped on the last attempt."""
    errors = res["errors"]
    if not errors:
        return res
    worked = res["upserted"] + res["deleted"]
    systemic = worked == 0 and (len(errors) > 1 or attempt < max_attempts)
    if systemic:
        raise RuntimeError(f"{len(errors)} document errors, none succeeded; first: {errors[0]}")
    res = {**res, "errors": [], "skips": res["skips"] + [
        {"source_id": e.get("source_id"), "title": e.get("title"), "reason": "index_failed",
         "detail": str(e.get("error"))[:200]} for e in errors]}
    return res


@activity.defn(name="process_batch")
async def process_batch(tenant_id: str, connector_id: str, batch_ref: str, checkpoint: dict | None) -> dict:
    """Write documents, then persist the checkpoint so a crashed sync resumes after this batch."""
    records = await asyncio.to_thread(writer.read_batch, batch_ref)

    async def beat():
        while True:
            activity.heartbeat("indexing")
            await asyncio.sleep(10)

    hb = asyncio.create_task(beat())
    t0 = time.monotonic()
    try:
        with tracing.span("connector.process_batch", **{"agentsearch.connector.id": connector_id,
                                                        "agentsearch.batch.records": len(records)}) as sp:
            res = await writer.process_records(tenant_id, connector_id, records)
            sp.set_attribute("agentsearch.batch.upserted", res["upserted"])
            sp.set_attribute("agentsearch.batch.errors", len(res["errors"]))
    finally:
        hb.cancel()
    res = settle(res, activity.info().attempt if activity.in_activity() else 1, PROCESS_ATTEMPTS)
    async with db.tenant_conn(tenant_id) as conn:
        await conn.execute("UPDATE connector SET checkpoint = %s::jsonb WHERE id = %s",
                           (json.dumps(checkpoint), connector_id))
    erased = set(res.pop("erased", []))
    if not settings().keep_sync_batches:  # raw copies off by default: the batch held full texts
        await asyncio.to_thread(objstore.delete, batch_ref)
    elif erased:  # a kept batch must not hold a copy of an item an erasure tombstone dropped
        keep = [json.dumps(r) + "\n" for r in records
                if (r.get("source_id") or (r.get("doc") or {}).get("source_id")) not in erased]
        await asyncio.to_thread(objstore.put_text, batch_ref, "".join(keep))
    res["process_ms"] = int((time.monotonic() - t0) * 1000)
    return res


@activity.defn(name="finish_sync")
async def finish_sync(tenant_id: str, run_id: str, status: str, upserted: int, skipped: int, deleted: int,
                      errors: list[dict], unchanged: int = 0, skipped_detail: dict | None = None,
                      stats: dict | None = None) -> None:
    async with db.tenant_conn(tenant_id) as conn:
        await conn.execute(
            """UPDATE sync_run SET status=%s, docs_upserted=%s, docs_skipped=%s, docs_deleted=%s, errors=%s::jsonb,
               docs_unchanged=%s, skipped=%s::jsonb, stats=%s::jsonb, finished_at=now() WHERE id=%s""",
            (status, upserted, skipped, deleted, json.dumps(errors[:50]), unchanged,
             json.dumps(skipped_detail or {}), json.dumps(stats or {}), run_id))


@activity.defn(name="progress_sync")
async def progress_sync(tenant_id: str, run_id: str, upserted: int, skipped: int, deleted: int,
                        errors: list[dict], unchanged: int = 0, skipped_detail: dict | None = None,
                        stats: dict | None = None) -> None:
    async with db.tenant_conn(tenant_id) as conn:
        await conn.execute(
            "UPDATE sync_run SET docs_upserted=%s, docs_skipped=%s, docs_deleted=%s, errors=%s::jsonb, "
            "docs_unchanged=%s, skipped=%s::jsonb, stats=%s::jsonb WHERE id=%s",
            (upserted, skipped, deleted, json.dumps(errors[:50]), unchanged, json.dumps(skipped_detail or {}),
             json.dumps(stats or {}), run_id))


# ---------------------------------------------------------------- task


async def _act(name: str, *args, timeout_s: float, task_id: str | None = None):
    return await activity.call(name, *args, attempts=PROCESS_ATTEMPTS, timeout_s=timeout_s,
                               non_retryable=NON_RETRYABLE, task_id=task_id)


async def run_sync(task) -> dict | Outcome:
    """Task handler. A retried attempt (its worker died) continues from the saved counters and the connector's
    persisted checkpoint."""
    p = task.payload
    inp = _from_checkpoint(task.checkpoint) if task.checkpoint else \
        SyncInput(tenant_id=str(p["tenant_id"]), connector_id=str(p["connector_id"]))
    if inp.run_id is None:
        try:
            b = await _act("begin_sync", inp.tenant_id, inp.connector_id, timeout_s=30, task_id=task.id)
        except ActivityError as e:
            return Outcome("failed", error=f"begin_sync: {e.cause!r}"[:300])
        inp.run_id, inp.kind, inp.checkpoint = b["run_id"], b["kind"], b["checkpoint"]
        await task.save(asdict(inp))
    status = "completed"
    try:
        while True:
            if task.cancel_requested:
                status = "cancelled"
                break
            f = await _act("fetch_batch", inp.tenant_id, inp.connector_id, inp.checkpoint, timeout_s=15 * 60,
                           task_id=task.id)
            r = await _act("process_batch", inp.tenant_id, inp.connector_id, f["batch_ref"], f["checkpoint"],
                           timeout_s=30 * 60, task_id=task.id)
            inp.checkpoint = f["checkpoint"]
            inp.add_stats({**f.get("stats", {}), "process_ms": r.get("process_ms", 0), "batches": 1,
                           "acl_updated": r.get("acl_updated", 0), "principals": r.get("principals", 0)})
            inp.upserted += r["upserted"]
            inp.unchanged += r["skipped"]
            for sk in r.get("skips", []):
                inp.skipped += 1
                reason = str(sk.get("reason") or "unsupported")
                inp.skip_reasons[reason] = inp.skip_reasons.get(reason, 0) + 1
                if len(inp.skipped_files) < MAX_SKIPPED_FILES:
                    inp.skipped_files.append(sk)
            inp.deleted += r["deleted"]
            inp.errors += r["errors"]
            inp.batches += 1
            await _act("progress_sync", inp.tenant_id, inp.run_id, inp.upserted, inp.skipped, inp.deleted,
                       inp.errors, inp.unchanged, inp.skipped_json(), inp.stats, timeout_s=30, task_id=task.id)
            await task.save(asdict(inp))  # resume point: after this batch
            if f["done"]:
                break
    except ActivityError as e:
        status = "failed"
        cause = e.cause
        inp.errors.append({"source_id": None,
                           "error": (getattr(cause, "message", None) or str(cause or e))[:300]})
    await _act("finish_sync", inp.tenant_id, inp.run_id, status, inp.upserted, inp.skipped, inp.deleted,
               inp.errors, inp.unchanged, inp.skipped_json(), inp.stats, timeout_s=30, task_id=task.id)
    result = {"run_id": inp.run_id, "status": status, "upserted": inp.upserted, "skipped": inp.skipped,
              "unchanged": inp.unchanged, "skip_reasons": inp.skip_reasons, "deleted": inp.deleted,
              "errors": len(inp.errors), "stats": inp.stats}
    return result if status == "completed" else Outcome("failed" if status == "failed" else "cancelled", result)


async def _sync_failed(task, reason: str) -> None:
    """Attempts exhausted (the sync kept killing its worker): close its sync_run as failed."""
    cp = task.checkpoint or {}
    if cp.get("run_id"):
        inp = _from_checkpoint(cp)
        inp.errors.append({"source_id": None, "error": f"sync {reason}: its worker stopped {task.attempt - 1} times"})
        await finish_sync(inp.tenant_id, inp.run_id, "failed", inp.upserted, inp.skipped, inp.deleted, inp.errors,
                          inp.unchanged, inp.skipped_json(), inp.stats)


# ---------------------------------------------------------------- client helpers


async def start_sync(tenant_id: str, connector_id: str, conn=None) -> str:
    """Enqueue a sync of the connector. -> the task id. Raises SyncAlreadyRunning / ConnectorNotFound."""
    if conn is None:
        async with db.tenant_conn(tenant_id) as c:
            return await start_sync(tenant_id, connector_id, c)
    c = await (await conn.execute(
        "SELECT 1 FROM connector WHERE id = %s AND status <> 'deleted'", (connector_id,))).fetchone()
    if c is None:
        raise ConnectorNotFound(connector_id)
    try:
        t = await queue.enqueue(conn, "sync", {"tenant_id": str(tenant_id), "connector_id": str(connector_id)},
                                tenant_id=tenant_id, singleton_key=workflow_id_for(str(connector_id)),
                                max_attempts=SYNC_MAX_ATTEMPTS)
    except queue.AlreadyActive as e:
        raise SyncAlreadyRunning(f"a sync is already running for connector {connector_id}") from e
    return str(t["id"])


async def cancel_sync(conn, connector_id: str) -> bool:
    """Ask a running sync of the connector to stop after its current batch."""
    return await queue.request_cancel(conn, singleton_key=workflow_id_for(str(connector_id))) is not None


def schedule_id_for(connector_id: str) -> str:
    return f"sync:{connector_id}"


async def set_schedule(tenant_id: str, connector_id: str, cron: str | None, paused: bool = False,
                       conn=None) -> None:
    """Create/replace (or delete, if cron is empty) the connector's sync schedule, in `conn`'s transaction when
    given. Raises cron.CronError for a bad expression."""
    if conn is None:
        async with db.tenant_conn(tenant_id) as c:
            return await set_schedule(tenant_id, connector_id, cron, paused, c)
    sid = schedule_id_for(str(connector_id))
    if not cron:
        await schedules.delete(conn, sid)
        return
    await schedules.upsert(conn, sid, "sync", cron, {"tenant_id": str(tenant_id), "connector_id": str(connector_id)},
                           tenant_id=tenant_id, paused=paused)


async def next_run(conn, connector_id: str):
    s = await schedules.get(conn, schedule_id_for(str(connector_id)))
    return None if s is None or s["paused"] else s["next_fire_at"]


async def reconcile_schedules() -> int:
    """Worker start: every active connector with a cron has its schedule row (the cutover from Temporal, whose
    schedules are gone, and any row lost since). Existing rows are left alone. -> rows created."""
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT c.id, c.tenant_id, c.schedule_cron, c.paused FROM connector c
               WHERE c.schedule_cron IS NOT NULL AND c.status <> 'deleted'
                 AND NOT EXISTS (SELECT 1 FROM task_schedule s WHERE s.id = 'sync:' || c.id::text)""")).fetchall()
        n = 0
        for r in rows:
            try:
                await schedules.upsert(conn, schedule_id_for(str(r["id"])), "sync", r["schedule_cron"],
                                       {"tenant_id": str(r["tenant_id"]), "connector_id": str(r["id"])},
                                       tenant_id=r["tenant_id"], paused=bool(r["paused"]))
                n += 1
            except Exception as e:
                log.warning("connector %s: cannot schedule %r: %s", r["id"], r["schedule_cron"], e)
    if n:
        log.info("created %d connector sync schedules", n)
    return n


TASKS = [Kind("sync", run_sync, queue="ingest", on_failure=_sync_failed,
              singleton=lambda p: workflow_id_for(str(p["connector_id"])))]
STARTUP = [reconcile_schedules]
