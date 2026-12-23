"""Retention: task kind `retention`, hourly schedule. Per tenant, with per-connector overrides in
retention_policy (NULL days = keep forever); deployment defaults from config:

  runs                 AS_RETENTION_RUN_DAYS (90)        runs older than this: deleted with events, retrievals,
                                                         verification rows, tasks; then empty chat sessions
  superseded_versions  AS_RETENTION_SUPERSEDED_DAYS (30) document versions superseded longer ago than this: deleted
                                                         (row with its text, raw copy blob)
  deleted_documents    AS_ERASURE_SOURCE_DELETE_GRACE_HOURS (1 h) grace before a source deletion is purged (days)
  unseen_documents     AS_RETENTION_UNSEEN_DAYS (off)    a connector with no completed sync for this long (broken,
                                                         revoked, paused): its documents are erased (reason retention)
  legal_hold           any row (days ignored)            nothing of the tenant / connector is deleted automatically
                                                         (runs, versions, source deletions, unseen); explicit admin and
                                                         subject requests still proceed

Every pass also: files a source_deleted erasure for any soft-deleted document that has none (documents deleted
before this pipeline existed, or released from a hold); releases scheduled erasures whose grace has passed on the lifecycle
clock; re-files erasures whose task ended without completing them; deletes staged sync batches older than
AS_STAGING_ORPHAN_HOURS (and every one when keep_sync_batches is off and no sync of that connector is running).
"""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from agentsearch import db, lifecycle, objstore
from agentsearch.config import settings
from agentsearch.lifecycle import pipeline
from agentsearch.lifecycle.stores import doc_blob_prefix
from agentsearch.tasks import queue, schedules
from agentsearch.tasks.worker import Kind

log = logging.getLogger("agentsearch.lifecycle.retention")
SCHEDULE_ID = "lifecycle-retention"
CRON = "23 * * * *"  # hourly: the erasure SLA sweep rides on it
BATCH = 500
KINDS = ("runs", "superseded_versions", "deleted_documents", "unseen_documents", "legal_hold")


def defaults() -> dict[str, float | None]:
    s = settings()
    return {"runs": s.retention_run_days, "superseded_versions": s.retention_superseded_days,
            "deleted_documents": s.erasure_source_delete_grace_hours / 24.0, "unseen_documents": s.retention_unseen_days,
            "legal_hold": None}


class Policies:
    """Resolved policy of one tenant: connector row > tenant row > deployment default."""

    def __init__(self, rows: list[dict]):
        self.rows = {(r["kind"], str(r["connector_id"]) if r["connector_id"] else None): r["days"] for r in rows}
        self.held_tenant = ("legal_hold", None) in self.rows
        self.held = {c for (k, c) in self.rows if k == "legal_hold" and c}

    def days(self, kind: str, connector_id: Any = None) -> float | None:
        for k in ((kind, str(connector_id)) if connector_id else None, (kind, None)):
            if k is not None and k in self.rows:
                return self.rows[k]
        return defaults()[kind]

    def on_hold(self, connector_id: Any = None) -> bool:
        return self.held_tenant or (connector_id is not None and str(connector_id) in self.held)


async def policies(conn, tenant_id: Any) -> Policies:
    return Policies(await (await conn.execute(
        "SELECT kind, connector_id, days FROM retention_policy WHERE tenant_id = %s", (str(tenant_id),))).fetchall())


async def grace_hours(conn, tenant_id: Any, connector_id: Any) -> float | None:
    """Hours before a source deletion is purged, or None while a legal hold applies."""
    p = await policies(conn, tenant_id)
    if p.on_hold(connector_id):
        return None
    d = p.days("deleted_documents", connector_id)
    return (d or 0) * 24.0


# ---------------------------------------------------------------- passes


async def _purge_runs(tid: str, cutoff: datetime) -> int:
    n = 0
    while True:
        async with db.system_conn() as conn:
            ids = [r["id"] for r in await (await conn.execute(
                "SELECT id FROM run WHERE tenant_id = %s AND created_at < %s AND status NOT IN ('queued', 'running') "
                "LIMIT %s", (tid, cutoff, BATCH))).fetchall()]
            if not ids:
                await conn.execute(
                    "DELETE FROM chat_session s WHERE s.tenant_id = %s AND s.updated_at < %s "
                    "AND NOT EXISTS (SELECT 1 FROM run r WHERE r.session_id = s.id)", (tid, cutoff))
                return n
            await conn.execute("DELETE FROM task WHERE tenant_id = %s AND idempotency_key = ANY(%s) "
                               "AND state NOT IN ('queued', 'running')", (tid, [f"run:{i}" for i in ids]))
            await conn.execute("DELETE FROM verification WHERE tenant_id = %s AND run_id = ANY(%s)", (tid, ids))
            await conn.execute("UPDATE chat_session SET active_run_id = NULL WHERE tenant_id = %s "
                               "AND active_run_id = ANY(%s)", (tid, ids))
            n += (await conn.execute("DELETE FROM run WHERE id = ANY(%s)", (ids,))).rowcount


async def _purge_versions(tid: str, connector_id: str, cutoff: datetime) -> int:
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """DELETE FROM document_version v USING document d
               WHERE v.tenant_id = %s AND d.tenant_id = v.tenant_id AND d.id = v.doc_id AND d.connector_id = %s
                 AND v.version < d.version
                 AND EXISTS (SELECT 1 FROM document_version n WHERE n.tenant_id = v.tenant_id
                             AND n.doc_id = v.doc_id AND n.version > v.version AND n.created_at < %s)
               RETURNING v.doc_id, v.version, v.raw_ref""", (tid, connector_id, cutoff))).fetchall()

    def blobs() -> None:
        for r in rows:
            if r["raw_ref"]:
                objstore.delete(r["raw_ref"])
            objstore.delete(f"{doc_blob_prefix(tid, r['doc_id'])}{r['version']}.txt")

    await asyncio.to_thread(blobs)
    return len(rows)


async def _erase_unseen(tid: str, connector_id: str, cutoff: datetime) -> int:
    async with db.system_conn() as conn:
        stale = await (await conn.execute(
            """SELECT 1 FROM connector c WHERE c.id = %s AND c.created_at < %s AND NOT EXISTS (
                 SELECT 1 FROM sync_run r WHERE r.connector_id = c.id AND r.status = 'completed'
                   AND r.finished_at >= %s)""", (connector_id, cutoff, cutoff))).fetchone()
    if stale is None:
        return 0
    async with db.tenant_conn(tid) as conn:
        docs = await (await conn.execute(
            "SELECT id FROM document WHERE connector_id = %s AND NOT deleted LIMIT %s", (connector_id, BATCH))).fetchall()
        for d in docs:
            await pipeline.file_document(conn, tid, d["id"], "retention")
    return len(docs)


async def _file_deleted(tid: str, p: Policies) -> int:
    """Soft-deleted documents with no erasure: file a source_deleted request (grace from the policy)."""
    async with db.tenant_conn(tid) as conn:
        docs = await (await conn.execute(
            """SELECT d.id, d.connector_id FROM document d WHERE d.deleted AND NOT EXISTS (
                 SELECT 1 FROM erasure_request r WHERE r.tenant_id = d.tenant_id AND r.kind = 'document'
                   AND r.state IN ('scheduled', 'running', 'failed') AND r.subject->>'doc_id' = d.id)
               LIMIT %s""", (BATCH,))).fetchall()
        n = 0
        for d in docs:
            if p.on_hold(d["connector_id"]):
                continue
            g = p.days("deleted_documents", d["connector_id"])
            await pipeline.file_document(conn, tid, d["id"], "source_deleted", delay_h=(g or 0) * 24.0)
            n += 1
    return n


async def release_due(now: datetime | None = None, tenant_id: Any = None) -> dict[str, int]:
    """SLA sweep: scheduled erasures whose grace ended on the lifecycle clock run now; erasures whose task ended
    without completing them get a new task."""
    now = now or lifecycle.now()
    out = {"released": 0, "refiled": 0}
    async with db.system_conn() as conn:
        due = await (await conn.execute(
            """UPDATE task t SET run_after = now() FROM erasure_request r
               WHERE r.task_id = t.id AND r.state = 'scheduled' AND r.run_after <= %s AND t.state = 'queued'
                 AND t.run_after > now() AND (%s::uuid IS NULL OR r.tenant_id = %s::uuid) RETURNING t.id""",
            (now, tenant_id, tenant_id))).fetchall()
        if due:
            await conn.execute("SELECT pg_notify(%s, 'system')", (queue.WAKE_CHANNEL,))
        out["released"] = len(due)
        lost = await (await conn.execute(
            """SELECT r.id, r.tenant_id, r.run_after FROM erasure_request r LEFT JOIN task t ON t.id = r.task_id
               WHERE r.state IN ('scheduled', 'running', 'failed') AND (t.id IS NULL OR t.state <> ALL(%s))
                 AND (%s::uuid IS NULL OR r.tenant_id = %s::uuid)""",
            (list(queue.LIVE), tenant_id, tenant_id))).fetchall()
        for r in lost:
            n = (await (await conn.execute("SELECT count(*) AS n FROM task WHERE idempotency_key LIKE %s",
                                           (f"erasure:{r['id']}%",))).fetchone())["n"]
            t = await queue.enqueue(conn, "erasure", {"request_id": str(r["id"])}, tenant_id=r["tenant_id"],
                                    queue="system", idempotency_key=f"erasure:{r['id']}:{n}",
                                    max_attempts=pipeline.TASK_MAX_ATTEMPTS)
            await conn.execute("UPDATE erasure_request SET task_id = %s, state = CASE WHEN state = 'failed' "
                               "THEN 'running' ELSE state END WHERE id = %s", (t["id"], r["id"]))
            out["refiled"] += 1
    return out


async def _staging(now_ts: float) -> int:
    """Staged sync batches: past the orphan age always; any age when batches are not kept and the connector has no
    live sync."""
    async with db.system_conn() as conn:
        live = {r["k"] for r in await (await conn.execute(
            "SELECT payload->>'connector_id' AS k FROM task WHERE kind = 'sync' AND state IN ('queued', 'running')"
        )).fetchall()}
    keep = settings().keep_sync_batches
    max_age = settings().staging_orphan_hours * 3600

    def work() -> int:
        n = 0
        for k in objstore.list_keys("batches"):
            parts = k.split("/")
            cid = parts[2] if len(parts) > 3 else None
            try:
                age = now_ts - objstore.modified_at(k)
            except FileNotFoundError:
                continue
            if age > max_age or (not keep and cid not in live):
                n += objstore.delete(k)
        return n

    return await asyncio.to_thread(work)


async def retention_pass(now: datetime | None = None, tenant_id: Any = None) -> dict[str, Any]:
    """One pass over every tenant (or one). `now` is the lifecycle clock (tests advance it)."""
    now = now or lifecycle.now()
    out: dict[str, Any] = {"runs": 0, "superseded_versions": 0, "unseen_documents": 0, "deleted_documents": 0}
    async with db.system_conn() as conn:
        tenants = [str(r["id"]) for r in await (await conn.execute(
            "SELECT id FROM tenant WHERE %s::uuid IS NULL OR id = %s::uuid", (tenant_id, tenant_id))).fetchall()]
    for tid in tenants:
        try:
            async with db.tenant_conn(tid) as conn:
                p = await policies(conn, tid)
                conns = [str(r["id"]) for r in await (await conn.execute("SELECT id FROM connector")).fetchall()]
            d = p.days("runs")
            if d is not None and not p.on_hold():
                out["runs"] += await _purge_runs(tid, now - timedelta(days=d))
            for cid in conns:
                if p.on_hold(cid):
                    continue
                d = p.days("superseded_versions", cid)
                if d is not None:
                    out["superseded_versions"] += await _purge_versions(tid, cid, now - timedelta(days=d))
                d = p.days("unseen_documents", cid)
                if d is not None:
                    out["unseen_documents"] += await _erase_unseen(tid, cid, now - timedelta(days=d))
            out["deleted_documents"] += await _file_deleted(tid, p)
        except Exception:
            log.exception("retention pass failed for tenant %s", tid)
    out.update(await release_due(now, tenant_id))
    if tenant_id is None:
        out["staged_batches"] = await _staging(now.timestamp())
    return out


async def run_retention(task) -> dict:
    return await retention_pass()


async def ensure_schedule() -> None:
    async with db.system_conn() as conn:
        await schedules.upsert(conn, SCHEDULE_ID, "retention", CRON)


TASKS = [Kind("retention", run_retention, queue="system", singleton=lambda p: "retention")]
STARTUP = [ensure_schedule]
