"""Erasure requests: phase 1 (filing, in the caller's transaction) and phase 2 (task kind `erasure`).

Phase 1 makes the subject invisible at once: a document is marked deleted and loses its ACL rows (nobody can read
it), a user loses every API key and session and their live runs are asked to stop. It inserts the erasure_request
(due_at = now + AS_ERASURE_SLA_HOURS), a tombstone for a document, and the task.

Phase 2 runs every registered store's purge handler in order (registry.ordered), saving the finished stores in the
task checkpoint after each one, so a task whose worker died resumes with the next store (handlers are idempotent,
so redoing the interrupted one is safe). A live run or task that still holds the subject defers the work (NotYet:
the task retries with backoff). Then every store's verify query must return 0; the receipt (per-store counts and
times, verification, SLA) is written with its sha256 digest, and the request drops its clear identifiers.

Tombstones (re-sync must not resurrect an erased document):
- while a request is scheduled or running, the writer drops every record of the source item, except that a
  scheduled `source_deleted` request is cancelled when the source re-creates the item during the grace period;
- after an `admin_request` erasure the tombstone stays: a record with the same content hash is dropped, a record
  with different content (the source re-created or changed the item) is ingested and lifts the tombstone;
- after a `source_deleted` or `retention` erasure the tombstone is removed: the item is gone from the source (or
  was not seen), so if the source re-creates it, it is ingested again.
"""
import hashlib
import json
import logging
from datetime import timedelta
from typing import Any

from agentsearch import db
from agentsearch.config import settings
from agentsearch.lifecycle import erased_ref, events, key, registry
from agentsearch.lifecycle.registry import Subject
from agentsearch.lifecycle.stores import NotYet
from agentsearch.tasks import queue
from agentsearch.tasks.worker import Kind, Outcome
from agentsearch.types import Principal

log = logging.getLogger("agentsearch.lifecycle")
LIVE = ("scheduled", "running")
TASK_MAX_ATTEMPTS = 60  # NotYet retries (live runs/syncs) back off up to 60 s each
PERSISTENT_REASONS = ("admin_request",)
RECEIPT_VERSION = 1


class NotFound(LookupError):
    pass


class Conflict(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def source_key(connector_id: Any, source_id: str) -> str:
    return hashlib.sha256(f"{connector_id}|{source_id}".encode()).hexdigest()


def subject_key(tenant_id: Any, kind: str, ident: str) -> str:
    return key(tenant_id, f"{kind}:{ident}")


# ---------------------------------------------------------------- phase 1


async def _insert(conn, tenant_id: Any, kind: str, reason: str, skey: str, subject: dict,
                  requested_by: Principal | None, delay_h: float = 0.0) -> dict:
    live = await (await conn.execute(
        "SELECT * FROM erasure_request WHERE tenant_id = %s AND kind = %s AND subject_key = %s AND state = ANY(%s)",
        (str(tenant_id), kind, skey, list(LIVE)))).fetchone()
    if live is not None:
        return live
    req = await (await conn.execute(
        """INSERT INTO erasure_request (tenant_id, kind, reason, subject_key, subject, requested_by, run_after, due_at)
           VALUES (%s, %s, %s, %s, %s::jsonb, %s, now() + make_interval(secs => %s),
                   now() + make_interval(secs => %s)) RETURNING *""",
        (str(tenant_id), kind, reason, skey, json.dumps(subject), requested_by.user_id if requested_by else None,
         delay_h * 3600,
         settings().erasure_sla_hours * 3600))).fetchone()
    t = await queue.enqueue(conn, "erasure", {"request_id": str(req["id"])}, tenant_id=tenant_id, queue="system",
                            idempotency_key=f"erasure:{req['id']}", max_attempts=TASK_MAX_ATTEMPTS,
                            run_after=req["run_after"])
    await conn.execute("UPDATE erasure_request SET task_id = %s WHERE id = %s", (t["id"], req["id"]))
    req["task_id"] = t["id"]
    await events.emit(conn, tenant_id, "erasure_requested", actor=requested_by, target_type="erasure_request",
                      target_id=str(req["id"]), details={"kind": kind, "reason": reason})
    return req


async def file_document(conn, tenant_id: Any, doc_id: str, reason: str = "admin_request",
                        requested_by: Principal | None = None, delay_h: float = 0.0) -> dict:
    """Phase 1 for a document, in `conn`'s transaction (a tenant connection). Raises NotFound."""
    d = await (await conn.execute(
        "SELECT id, connector_id, source_id, content_hash, deleted FROM document WHERE tenant_id = %s AND id = %s "
        "FOR UPDATE", (str(tenant_id), doc_id))).fetchone()
    if d is None:
        raise NotFound(doc_id)
    if not d["deleted"]:
        await conn.execute("UPDATE document SET deleted = true, updated_at = now() WHERE id = %s", (doc_id,))
    await conn.execute("DELETE FROM document_acl WHERE doc_id = %s", (doc_id,))
    req = await _insert(conn, tenant_id, "document", reason, subject_key(tenant_id, "document", doc_id),
                        {"doc_id": doc_id, "connector_id": str(d["connector_id"]), "source_id": d["source_id"]},
                        requested_by, delay_h)
    await conn.execute(
        """INSERT INTO erasure_tombstone (tenant_id, connector_id, source_key, content_hash, request_id, persistent)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (tenant_id, connector_id, source_key) DO UPDATE SET content_hash = EXCLUDED.content_hash,
             request_id = EXCLUDED.request_id, persistent = EXCLUDED.persistent OR erasure_tombstone.persistent""",
        (str(tenant_id), d["connector_id"], source_key(d["connector_id"], d["source_id"]), d["content_hash"],
         req["id"], req["reason"] in PERSISTENT_REASONS))
    return req


async def file_user(conn, tenant_id: Any, user_id: Any, requested_by: Principal | None = None) -> dict:
    """Phase 1 for a user (data-subject request). Raises NotFound, Conflict(last_admin)."""
    u = await (await conn.execute("SELECT id, email, role, kind FROM app_user WHERE tenant_id = %s AND id = %s "
                                  "FOR UPDATE", (str(tenant_id), user_id))).fetchone()
    if u is None:
        raise NotFound(str(user_id))
    if u["role"] == "admin":
        others = await (await conn.execute(
            "SELECT count(*) AS n FROM app_user WHERE tenant_id = %s AND role = 'admin' AND kind = 'human' "
            "AND id <> %s", (str(tenant_id), user_id))).fetchone()
        if others["n"] == 0:
            raise Conflict("last_admin", "the last admin cannot be erased")
    await conn.execute("UPDATE api_key SET revoked_at = COALESCE(revoked_at, now()) WHERE tenant_id = %s "
                       "AND user_id = %s", (str(tenant_id), user_id))
    for r in await (await conn.execute("SELECT id FROM run WHERE user_id = %s AND status IN ('queued', 'running')",
                                       (user_id,))).fetchall():
        await queue.request_cancel(conn, idempotency_key=f"run:{r['id']}")
    return await _insert(conn, tenant_id, "user", "subject_request",
                         subject_key(tenant_id, "user", str(user_id)),
                         {"user_id": str(user_id), "email": u["email"]}, requested_by)


async def tombstone_blocks(conn, tenant_id: Any, connector_id: Any, source_id: str, content_hash: str | None,
                           mutate: bool = True) -> bool:
    """Writer hook: must this record of the source item be dropped? With mutate (inside the write transaction) a
    scheduled source_deleted request is cancelled by the re-creation, and a lifted tombstone is removed."""
    t = await (await conn.execute(
        """SELECT t.content_hash, t.persistent, r.id AS request_id, r.state, r.reason FROM erasure_tombstone t
           LEFT JOIN erasure_request r ON r.id = t.request_id
           WHERE t.tenant_id = %s AND t.connector_id = %s AND t.source_key = %s""",
        (str(tenant_id), str(connector_id), source_key(connector_id, source_id)))).fetchone()
    if t is None:
        return False
    if t["state"] in LIVE:
        if t["state"] == "scheduled" and t["reason"] == "source_deleted":
            if not mutate:
                return False
            cancelled = await (await conn.execute(
                "UPDATE erasure_request SET state = 'cancelled', completed_at = now(), subject = NULL, "
                "error = 'the source re-created the item' WHERE id = %s AND state = 'scheduled' RETURNING id",
                (t["request_id"],))).fetchone()
            if cancelled is None:
                return True  # the purge started meanwhile
        else:
            return True
    elif t["persistent"] and content_hash is not None and t["content_hash"] == content_hash:
        return True
    if mutate:
        await conn.execute("DELETE FROM erasure_tombstone WHERE tenant_id = %s AND connector_id = %s "
                           "AND source_key = %s", (str(tenant_id), str(connector_id),
                                                   source_key(connector_id, source_id)))
    return False


async def lift_tombstone(conn, tenant_id: Any, connector_id: Any, source_id: str) -> bool:
    cur = await conn.execute("DELETE FROM erasure_tombstone WHERE tenant_id = %s AND connector_id = %s "
                             "AND source_key = %s AND NOT EXISTS (SELECT 1 FROM erasure_request r WHERE "
                             "r.id = erasure_tombstone.request_id AND r.state IN ('scheduled', 'running'))",
                             (str(tenant_id), str(connector_id), source_key(connector_id, source_id)))
    return cur.rowcount > 0


# ---------------------------------------------------------------- phase 2


def _subject(req: dict) -> Subject:
    s = req["subject"] or {}
    tid = str(req["tenant_id"])
    if req["kind"] == "document":
        return Subject("document", tid, str(req["id"]), erased_ref(tid, s["doc_id"]), doc_id=s["doc_id"],
                       connector_id=s["connector_id"], source_id=s["source_id"])
    return Subject("user", tid, str(req["id"]), erased_ref(tid, f"user:{s['user_id']}"), user_id=s["user_id"],
                   email=s.get("email"))


def digest(receipt: dict) -> str:
    """sha256 over the canonical JSON of the receipt (sorted keys, no whitespace). Anyone holding the receipt can
    recompute it; the stored digest proves the receipt was not edited after the fact."""
    body = json.dumps(receipt, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode()).hexdigest()


def _iso(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


async def run_erasure(task) -> Any:
    rid = task.payload["request_id"]
    async with db.system_conn() as conn:
        req = await (await conn.execute("SELECT * FROM erasure_request WHERE id = %s FOR UPDATE", (rid,))).fetchone()
        if req is None or req["state"] in ("completed", "cancelled"):
            return {"request_id": rid, "state": req["state"] if req else "missing"}
        if req["kind"] == "document" and req["reason"] == "source_deleted" and req["state"] == "scheduled":
            d = await (await conn.execute("SELECT deleted FROM document WHERE tenant_id = %s AND id = %s",
                                          (req["tenant_id"], req["subject"]["doc_id"]))).fetchone()
            if d is not None and not d["deleted"]:  # re-created by the source during the grace period
                await conn.execute("UPDATE erasure_request SET state = 'cancelled', completed_at = now(), "
                                   "subject = NULL, error = 'the source re-created the item' WHERE id = %s", (rid,))
                return {"request_id": rid, "state": "cancelled"}
        await conn.execute("UPDATE erasure_request SET state = 'running', started_at = COALESCE(started_at, now()), "
                           "error = NULL WHERE id = %s", (rid,))
    s = _subject(req)
    cp = task.checkpoint or {"stores": {}}
    stores = registry.ordered(s.kind)
    try:
        for st in stores:
            if st.name in cp["stores"]:
                continue
            n = await st.purge(s.kind)(s)
            async with db.system_conn() as conn:
                at = (await (await conn.execute("SELECT now() AS t")).fetchone())["t"]
            cp["stores"][st.name] = {"purged": int(n), "at": at.isoformat()}
            await task.save(cp)
        remaining = {}
        for st in stores:
            v = st.verify(s.kind)
            remaining[st.name] = int(await v(s)) if v is not None else None
    except NotYet as e:
        await _note(rid, f"waiting: {e}")
        raise
    left = {k: v for k, v in remaining.items() if v}
    if left:
        msg = f"verification found data left in {left}"
        await _note(rid, msg)
        if task.attempt < task.max_attempts:
            raise RuntimeError(msg)
        await _finish_failed(rid, msg)
        return Outcome("failed", {"request_id": rid}, msg)
    return await _complete(req, s, stores, cp, remaining)


async def _note(rid: str, msg: str) -> None:
    async with db.system_conn() as conn:
        await conn.execute("UPDATE erasure_request SET error = %s WHERE id = %s", (msg[:500], rid))


async def _finish_failed(rid: str, msg: str) -> None:
    async with db.system_conn() as conn:
        await conn.execute("UPDATE erasure_request SET state = 'failed', error = %s WHERE id = %s AND state = "
                           "'running'", (msg[:500], rid))


async def _complete(req: dict, s: Subject, stores, cp: dict, remaining: dict) -> dict:
    async with db.system_conn() as conn:
        now = (await (await conn.execute("SELECT now() AS t")).fetchone())["t"]
        started = (await (await conn.execute("SELECT started_at FROM erasure_request WHERE id = %s",
                                             (req["id"],))).fetchone())["started_at"]
        receipt = {
            "version": RECEIPT_VERSION, "request_id": str(req["id"]), "tenant_id": str(req["tenant_id"]),
            "kind": req["kind"], "reason": req["reason"], "subject_key": req["subject_key"],
            "requested_by": str(req["requested_by"]) if req["requested_by"] else None,
            "requested_at": _iso(req["requested_at"]), "due_at": _iso(req["due_at"]), "started_at": _iso(started),
            "completed_at": now.isoformat(), "within_sla": now <= req["due_at"],
            "stores": [{"store": st.name, "kind": st.kind, "tables": sorted(set(st.doc_tables if s.kind == "document"
                                                                               else st.user_tables)),
                        "purged": cp["stores"][st.name]["purged"], "at": cp["stores"][st.name]["at"],
                        "remaining": remaining.get(st.name)} for st in stores],
            "purged_total": sum(cp["stores"][st.name]["purged"] for st in stores),
            "not_covered": ["database backups (aged out by their retention)",
                            "copies outside this deployment (webhook receivers, the SIEM / audit export destination, the "
                                            "source system, browser caches)"],
        }
        dg = digest(receipt)
        await conn.execute(
            """UPDATE erasure_request SET state = 'completed', completed_at = %s, subject = NULL, error = NULL,
                 receipt = %s::jsonb, receipt_digest = %s WHERE id = %s""", (now, json.dumps(receipt), dg, req["id"]))
        if s.kind == "document" and req["reason"] not in PERSISTENT_REASONS:
            await conn.execute("DELETE FROM erasure_tombstone WHERE tenant_id = %s AND request_id = %s",
                               (req["tenant_id"], req["id"]))
        await events.emit(conn, req["tenant_id"], "erasure_completed",
                          target_type="erasure_request", target_id=str(req["id"]),
                          details={"kind": req["kind"], "reason": req["reason"], "receipt_digest": dg})
    return {"request_id": str(req["id"]), "state": "completed", "receipt_digest": dg}


async def _erasure_failed(task, reason: str) -> None:
    await _finish_failed(task.payload["request_id"], f"erasure {reason}: see the task error")


TASKS = [Kind("erasure", run_erasure, queue="system", on_failure=_erasure_failed, max_attempts=TASK_MAX_ATTEMPTS)]


# ---------------------------------------------------------------- verification of a stored receipt


async def verify_receipt(tenant_id: Any, request_id: Any, subject_id: str | None = None) -> dict:
    """Recompute the receipt digest, and when the caller names the subject (document id or user id) check that it
    matches the receipt's subject_key and run every store's verify query again (all must be 0)."""
    async with db.tenant_conn(tenant_id) as conn:
        req = await (await conn.execute("SELECT * FROM erasure_request WHERE id = %s", (str(request_id),))).fetchone()
    if req is None:
        raise NotFound(str(request_id))
    if req["receipt"] is None:
        raise Conflict("not_completed", f"the request is {req['state']}")
    out: dict[str, Any] = {"request_id": str(request_id), "digest_ok": digest(req["receipt"]) == req["receipt_digest"],
                           "receipt_digest": req["receipt_digest"]}
    if subject_id is not None:
        match = subject_key(tenant_id, req["kind"], subject_id) == req["subject_key"]
        out["subject_matches"] = match
        if match:
            fake = {**req, "subject": ({"doc_id": subject_id, "connector_id": subject_id.split(":", 1)[0],
                                        "source_id": subject_id.split(":", 1)[-1]} if req["kind"] == "document"
                                       else {"user_id": subject_id, "email": None})}
            s = _subject(fake)
            remaining = {}
            for st in registry.ordered(s.kind):
                v = st.verify(s.kind)
                if v is not None and not (s.kind == "user" and st.name == "access_log"):  # needs the email
                    remaining[st.name] = int(await v(s))
            out["remaining"] = remaining
            out["verified"] = out["digest_ok"] and not any(remaining.values())
    return out


def sla() -> timedelta:
    return timedelta(hours=settings().erasure_sla_hours)
