"""Built-in stores of the purge registry (registry.py). Every handler runs as the system role with an explicit
tenant filter, is idempotent, and returns the number of rows/objects removed or rewritten.

Document erasure, in order:
   5 valkey_run_streams  live run event streams (24 h TTL) of runs that saw the document: deleted
  10 runs                runs that retrieved, cited or showed the document: every answer field is withdrawn
                         (`{"redacted": true, "reason": "source_erased"}`, as read-time redaction does), citations of
                         the document become tombstones keeping their [Sn] id, its excerpts leave every event, answer
                         deltas are emptied, the run task's checkpoint/result are dropped; run_retrieval and
                         verification rows for it are deleted
  20 monitor_event       matches: deleted
  25 access_log          audit rows: document id replaced by its erased: ref (audit_redact.py)
  30 tasks               any other task payload/result/checkpoint naming it: scrubbed
  35 connector_state     connector checkpoint entries, connector_skip, sync_run errors/skips naming its source id
  40 object_store        raw text copies (docs/<t>/<doc>/) and the document's lines in staged sync batches
  50 opensearch          index documents (when OpenSearch is configured)
  60 document            document, document_acl, document_version (text), chunk, chunk_index, outbox, index_state

User erasure: valkey streams and runs of the user (with events, retrievals, tasks, chat sessions), monitors and
their matches, audit rows (query text removed, email pseudonymised), budgets, connector handoffs, then the account
(API keys and sessions, group memberships, the local identity-graph principal) and in-process caches.
"""
import asyncio
import copy
import json
from datetime import timedelta
from typing import Any

from agentsearch import db, objstore, runlog
from agentsearch.agent.basis import set_path
from agentsearch.lifecycle import audit_redact, erased_ref
from agentsearch.lifecycle.registry import Store, Subject, register, table_store
from agentsearch.lifecycle.scrub import Scrubber

WITHDRAWN = {"redacted": True, "reason": "source_erased"}
LIVE_RUN = ("queued", "running")
TERMINAL_TASK = ("completed", "failed", "cancelled", "timed_out")


class NotYet(Exception):
    """A live run or task still holds the subject; the erasure task retries later (its finished stores stay done)."""


async def _one(sql: str, params: Any) -> int:
    async with db.system_conn() as conn:
        r = await (await conn.execute(sql, params)).fetchone()
        return int(next(iter(r.values())) or 0) if r else 0


# ---------------------------------------------------------------- runs (document)

AFFECTED_RUNS = """
SELECT r.id, r.status FROM run r WHERE r.tenant_id = %(t)s AND (
  EXISTS (SELECT 1 FROM run_retrieval x WHERE x.tenant_id = %(t)s AND x.run_id = r.id AND x.doc_id = %(d)s)
  OR strpos(COALESCE(r.output::text, ''), %(d)s) > 0 OR strpos(COALESCE(r.basis::text, ''), %(d)s) > 0
  OR EXISTS (SELECT 1 FROM run_event e WHERE e.tenant_id = %(t)s AND e.run_id = r.id
             AND strpos(e.data::text, %(d)s) > 0))"""


async def _affected_runs(s: Subject, conn=None, lock: bool = False) -> list[dict]:
    sql = AFFECTED_RUNS + (" FOR UPDATE OF r" if lock else "")
    if conn is not None:
        return await (await conn.execute(sql, {"t": s.tenant_id, "d": s.doc_id})).fetchall()
    async with db.system_conn() as c:
        return await (await c.execute(sql, {"t": s.tenant_id, "d": s.doc_id})).fetchall()


def withdraw(output: Any, basis: dict | None, sc: Scrubber) -> tuple[Any, dict | None]:
    """An affected run's output and basis: every field withdrawn, the document's citations tombstoned."""
    out = copy.deepcopy(output)
    b = copy.deepcopy(basis) if basis is not None else None
    for fname, fb in (b or {}).items():
        fb["citations"] = sc(fb.get("citations") or [])
        fb["reasoning"] = ""
        fb["redacted"] = True
        if out is not None:
            set_path(out, fname, dict(WITHDRAWN))
    if isinstance(out, dict) and "answer" in out:
        out["answer"] = dict(WITHDRAWN)
    return sc(out), b


def _event(type_: str, data: dict, out: Any, basis: dict | None, sc: Scrubber) -> dict:
    d = copy.deepcopy(data)
    if type_ == "delta":
        d["text"] = ""
    elif type_ in ("final", "error"):
        if "output" in d:
            d["output"] = out
        if "basis" in d:
            d["basis"] = basis
    return sc(d)


async def _streams_live_check(runs: list[dict]) -> None:
    live = [str(r["id"]) for r in runs if r["status"] in LIVE_RUN]
    if live:
        raise NotYet(f"runs still running: {', '.join(live[:5])}")


async def _delete_streams(run_ids: list[str]) -> int:
    if not run_ids:
        return 0
    keys = [k for rid in run_ids for k in (f"run:{rid}", f"run:{rid}:seq")]
    return int(await runlog.client().delete(*keys))


async def _streams_naming(tenant_id: str, needle: str, user_id: str | None = None) -> int:
    """Live streams (runs of the last TTL + 1 h) whose events contain `needle` (or, with user_id, any stream of
    the user's runs)."""
    since = timedelta(seconds=runlog.TTL_S + 3600)
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT id FROM run WHERE tenant_id = %s AND created_at > now() - %s AND (%s::uuid IS NULL OR user_id = %s)",
            (tenant_id, since, user_id, user_id))).fetchall()
    n = 0
    for r in rows:
        entries = await runlog.client().xrange(f"run:{r['id']}")
        if entries and (user_id or any(needle in json.dumps(f) for _, f in entries)):
            n += 1
    return n


async def purge_streams_doc(s: Subject) -> int:
    runs = await _affected_runs(s)
    await _streams_live_check(runs)
    return await _delete_streams([str(r["id"]) for r in runs])


async def verify_streams_doc(s: Subject) -> int:
    return await _streams_naming(s.tenant_id, s.doc_id)


async def purge_runs_doc(s: Subject) -> int:
    sc = Scrubber(s.doc_id, s.ref)
    n = 0
    async with db.system_conn() as conn:
        runs = await _affected_runs(s, conn, lock=True)
        await _streams_live_check(runs)
        for r in runs:
            row = await (await conn.execute("SELECT output, basis FROM run WHERE id = %s", (r["id"],))).fetchone()
            out, basis = withdraw(row["output"], row["basis"], sc)
            await conn.execute("UPDATE run SET output = %s::jsonb, basis = %s::jsonb WHERE id = %s",
                               (json.dumps(out), json.dumps(basis) if basis is not None else None, r["id"]))
            evs = await (await conn.execute(
                "SELECT seq, type, data FROM run_event WHERE tenant_id = %s AND run_id = %s ORDER BY seq",
                (s.tenant_id, r["id"]))).fetchall()
            for e in evs:
                new = _event(e["type"], e["data"], out, basis, sc)
                if new != e["data"]:
                    await conn.execute("UPDATE run_event SET data = %s::jsonb WHERE tenant_id = %s AND run_id = %s "
                                       "AND seq = %s", (json.dumps(new), s.tenant_id, r["id"], e["seq"]))
            # the agent's checkpoint holds its conversation (tool results with excerpts)
            await conn.execute(
                "UPDATE task SET checkpoint = NULL, result = NULL WHERE idempotency_key = %s AND state = ANY(%s)",
                (f"run:{r['id']}", list(TERMINAL_TASK)))
            n += 1
        n += (await conn.execute("DELETE FROM run_retrieval WHERE tenant_id = %s AND doc_id = %s",
                                 (s.tenant_id, s.doc_id))).rowcount
        n += (await conn.execute("DELETE FROM verification WHERE tenant_id = %s AND doc_id = %s",
                                 (s.tenant_id, s.doc_id))).rowcount
    return n


async def verify_runs_doc(s: Subject) -> int:
    return len(await _affected_runs(s)) + await _one(
        "SELECT count(*) FROM verification WHERE tenant_id = %s AND doc_id = %s", (s.tenant_id, s.doc_id))


# ---------------------------------------------------------------- tasks (document)

TASKS_NAMING = """
SELECT id, state, payload, result, checkpoint FROM task WHERE tenant_id = %(t)s AND (
  strpos(payload::text, %(d)s) > 0 OR strpos(COALESCE(result::text, ''), %(d)s) > 0
  OR strpos(COALESCE(checkpoint::text, ''), %(d)s) > 0
  OR (kind = 'sync' AND payload->>'connector_id' = %(c)s AND (
      strpos(COALESCE(result::text, ''), %(sq)s) > 0 OR strpos(COALESCE(checkpoint::text, ''), %(sq)s) > 0)))"""


def _task_params(s: Subject) -> dict:
    return {"t": s.tenant_id, "d": s.doc_id, "c": s.connector_id, "sq": json.dumps(s.source_id)}


async def purge_tasks_doc(s: Subject) -> int:
    n = 0
    async with db.system_conn() as conn:
        rows = await (await conn.execute(TASKS_NAMING + " FOR UPDATE", _task_params(s))).fetchall()
        live = [r for r in rows if r["state"] not in TERMINAL_TASK]
        if live:
            raise NotYet(f"{len(live)} live task(s) name the document")
        for r in rows:
            sc = Scrubber(s.doc_id, s.ref, s.source_id)
            vals = [sc(r[k]) if r[k] is not None else None for k in ("payload", "result", "checkpoint")]
            await conn.execute(
                "UPDATE task SET payload = %s::jsonb, result = %s::jsonb, checkpoint = %s::jsonb WHERE id = %s",
                (*(json.dumps(v) if v is not None else None for v in vals), r["id"]))
            n += 1
    return n


async def verify_tasks_doc(s: Subject) -> int:
    async with db.system_conn() as conn:
        return len(await (await conn.execute(TASKS_NAMING, _task_params(s))).fetchall())


# ---------------------------------------------------------------- connector state (document)


async def purge_connector_doc(s: Subject) -> int:
    n = 0
    sq = json.dumps(s.source_id)
    async with db.system_conn() as conn:
        c = await (await conn.execute("SELECT checkpoint FROM connector WHERE tenant_id = %s AND id = %s FOR UPDATE",
                                      (s.tenant_id, s.connector_id))).fetchone()
        if c and c["checkpoint"] is not None:
            sc = Scrubber(s.doc_id, s.ref, s.source_id)
            cp = sc(c["checkpoint"])
            if sc.changed:
                await conn.execute("UPDATE connector SET checkpoint = %s::jsonb WHERE id = %s",
                                   (json.dumps(cp), s.connector_id))
                n += 1
        n += (await conn.execute(
            "DELETE FROM connector_skip WHERE tenant_id = %s AND connector_id = %s AND source_id = %s",
            (s.tenant_id, s.connector_id, s.source_id))).rowcount
        runs = await (await conn.execute(
            "SELECT id, errors, skipped FROM sync_run WHERE tenant_id = %s AND connector_id = %s "
            "AND (strpos(errors::text, %s) > 0 OR strpos(skipped::text, %s) > 0)",
            (s.tenant_id, s.connector_id, sq, sq))).fetchall()
        for r in runs:
            sc = Scrubber(s.doc_id, s.ref, s.source_id)
            await conn.execute("UPDATE sync_run SET errors = %s::jsonb, skipped = %s::jsonb WHERE id = %s",
                               (json.dumps(sc(r["errors"])), json.dumps(sc(r["skipped"])), r["id"]))
            n += 1
    return n


async def verify_connector_doc(s: Subject) -> int:
    sq = json.dumps(s.source_id)
    return await _one(
        """SELECT (SELECT count(*) FROM connector WHERE tenant_id = %(t)s AND id = %(c)s
                    AND strpos(COALESCE(checkpoint::text, ''), %(sq)s) > 0)
                + (SELECT count(*) FROM connector_skip WHERE tenant_id = %(t)s AND connector_id = %(c)s
                    AND source_id = %(s)s)
                + (SELECT count(*) FROM sync_run WHERE tenant_id = %(t)s AND connector_id = %(c)s
                    AND (strpos(errors::text, %(sq)s) > 0 OR strpos(skipped::text, %(sq)s) > 0)) AS n""",
        {"t": s.tenant_id, "c": s.connector_id, "s": s.source_id, "sq": sq})


# ---------------------------------------------------------------- object store (document)


def doc_blob_prefix(tenant_id: str, doc_id: str) -> str:
    return f"docs/{tenant_id}/{doc_id}/"


def batch_prefix(tenant_id: str, connector_id: str) -> str:
    return f"batches/{tenant_id}/{connector_id}/"


def _line_names(line: str, s: Subject) -> bool:
    if s.doc_id in line:
        return True
    try:
        r = json.loads(line)
    except ValueError:
        return False
    return r.get("source_id") == s.source_id or (r.get("doc") or {}).get("source_id") == s.source_id


def _batches_naming(s: Subject, rewrite: bool) -> int:
    n = 0
    for k in objstore.list_keys(batch_prefix(s.tenant_id, s.connector_id)):
        if not k.endswith(".ndjson"):  # a crashed put's .tmp: it is garbage, and may hold the document
            if not rewrite or objstore.delete(k):
                n += 1
            continue
        try:
            lines = objstore.get_text(k).split("\n")
        except FileNotFoundError:
            continue
        keep = [ln for ln in lines if not (ln.strip() and _line_names(ln, s))]
        if len(keep) != len(lines):
            n += 1
            if rewrite:
                objstore.put_text(k, "\n".join(keep))
    return n


async def purge_blobs_doc(s: Subject) -> int:
    async with db.system_conn() as conn:
        refs = await (await conn.execute(
            "SELECT raw_ref FROM document_version WHERE tenant_id = %s AND doc_id = %s AND raw_ref IS NOT NULL "
            "UNION SELECT raw_ref FROM document WHERE tenant_id = %s AND id = %s AND raw_ref IS NOT NULL",
            (s.tenant_id, s.doc_id, s.tenant_id, s.doc_id))).fetchall()

    def work() -> int:
        n = sum(1 for r in refs if objstore.delete(r["raw_ref"]))
        n += objstore.delete_prefix(doc_blob_prefix(s.tenant_id, s.doc_id))
        return n + _batches_naming(s, rewrite=True)

    return await asyncio.to_thread(work)


async def verify_blobs_doc(s: Subject) -> int:
    def work() -> int:
        return len(objstore.list_keys(doc_blob_prefix(s.tenant_id, s.doc_id))) + _batches_naming(s, rewrite=False)
    return await asyncio.to_thread(work)


# ---------------------------------------------------------------- OpenSearch (document)


def _os_query(s: Subject) -> dict:
    return {"bool": {"filter": [{"term": {"tenant_id": s.tenant_id}}, {"term": {"doc_id": s.doc_id}}]}}


def _os_on() -> bool:
    from agentsearch import index
    return "opensearch" in index.configured()


async def purge_opensearch_doc(s: Subject) -> int:
    if not _os_on():
        return 0
    from agentsearch.config import settings
    from agentsearch.index.mappings import os_client
    r = await os_client().delete_by_query(index=settings().chunks_index, body={"query": _os_query(s)},
                                          conflicts="proceed", refresh=True, ignore_unavailable=True)
    return int(r.get("deleted", 0))


async def verify_opensearch_doc(s: Subject) -> int:
    if not _os_on():
        return 0
    from agentsearch.config import settings
    from agentsearch.index.mappings import os_client
    r = await os_client().count(index=settings().chunks_index, body={"query": _os_query(s)}, ignore_unavailable=True)
    return int(r.get("count", 0))


# ---------------------------------------------------------------- document rows (document)

DOC_ROW_TABLES = ("document", "document_acl", "document_version", "chunk", "chunk_index", "outbox", "index_state")


async def purge_document_rows(s: Subject) -> int:
    n = 0
    args = (s.tenant_id, s.doc_id)
    async with db.system_conn() as conn:
        # outbox first: waits for a projector batch holding this document's rows, so its index_state write lands
        # before ours
        n += (await conn.execute("DELETE FROM outbox WHERE tenant_id = %s AND doc_id = %s", args)).rowcount
        n += (await conn.execute("DELETE FROM chunk_index WHERE tenant_id = %s AND doc_id = %s", args)).rowcount
        for t in ("chunk", "document_version", "document_acl"):
            n += (await conn.execute(f"DELETE FROM {t} WHERE tenant_id = %s AND doc_id = %s", args)).rowcount
        n += (await conn.execute("DELETE FROM document WHERE tenant_id = %s AND id = %s", args)).rowcount
        await conn.execute("DELETE FROM outbox WHERE tenant_id = %s AND doc_id = %s", args)  # the triggers' rows
        n += (await conn.execute("DELETE FROM index_state WHERE tenant_id = %s AND doc_id = %s", args)).rowcount
    return n


async def verify_document_rows(s: Subject) -> int:
    parts = " + ".join(f"(SELECT count(*) FROM {t} WHERE tenant_id = %(t)s AND {'id' if t == 'document' else 'doc_id'}"
                       " = %(d)s)" for t in DOC_ROW_TABLES)
    return await _one(f"SELECT {parts} AS n", {"t": s.tenant_id, "d": s.doc_id})


# ---------------------------------------------------------------- user stores


async def _user_runs(s: Subject, conn) -> list[dict]:
    return await (await conn.execute("SELECT id, status FROM run WHERE tenant_id = %s AND user_id = %s",
                                     (s.tenant_id, s.user_id))).fetchall()


async def purge_streams_user(s: Subject) -> int:
    async with db.system_conn() as conn:
        runs = await _user_runs(s, conn)
    await _streams_live_check(runs)
    return await _delete_streams([str(r["id"]) for r in runs])


async def verify_streams_user(s: Subject) -> int:
    return await _streams_naming(s.tenant_id, "", user_id=s.user_id)


async def purge_runs_user(s: Subject) -> int:
    n = 0
    async with db.system_conn() as conn:
        runs = await _user_runs(s, conn)
        await _streams_live_check(runs)
        ids = [r["id"] for r in runs]
        if ids:
            n += (await conn.execute("DELETE FROM task WHERE tenant_id = %s AND idempotency_key = ANY(%s)",
                                     (s.tenant_id, [f"run:{i}" for i in ids]))).rowcount
            n += (await conn.execute("DELETE FROM verification WHERE tenant_id = %s AND run_id = ANY(%s)",
                                     (s.tenant_id, ids))).rowcount
            n += (await conn.execute("UPDATE chat_session SET active_run_id = NULL WHERE tenant_id = %s "
                                     "AND active_run_id = ANY(%s)", (s.tenant_id, ids))).rowcount
        n += (await conn.execute("DELETE FROM run WHERE tenant_id = %s AND user_id = %s",
                                 (s.tenant_id, s.user_id))).rowcount
        n += (await conn.execute("DELETE FROM chat_session WHERE tenant_id = %s AND user_id = %s",
                                 (s.tenant_id, s.user_id))).rowcount
    return n


async def verify_runs_user(s: Subject) -> int:
    return await _one(
        "SELECT (SELECT count(*) FROM run WHERE tenant_id = %(t)s AND user_id = %(u)s) + "
        "(SELECT count(*) FROM chat_session WHERE tenant_id = %(t)s AND user_id = %(u)s) AS n",
        {"t": s.tenant_id, "u": s.user_id})


async def purge_monitors_user(s: Subject) -> int:
    async with db.system_conn() as conn:
        return (await conn.execute("DELETE FROM monitor WHERE tenant_id = %s AND user_id = %s",
                                   (s.tenant_id, s.user_id))).rowcount


async def verify_monitors_user(s: Subject) -> int:
    return await _one("SELECT count(*) FROM monitor WHERE tenant_id = %s AND user_id = %s", (s.tenant_id, s.user_id))


async def purge_budget_user(s: Subject) -> int:
    async with db.system_conn() as conn:
        n = (await conn.execute("DELETE FROM budget WHERE tenant_id = %s AND scope = %s",
                                (s.tenant_id, f"user:{s.user_id}"))).rowcount
        n += (await conn.execute("DELETE FROM budget_reservation WHERE tenant_id = %s AND user_id = %s",
                                 (s.tenant_id, s.user_id))).rowcount
        return n


async def verify_budget_user(s: Subject) -> int:
    return await _one(
        "SELECT (SELECT count(*) FROM budget WHERE tenant_id = %(t)s AND scope = %(sc)s) + "
        "(SELECT count(*) FROM budget_reservation WHERE tenant_id = %(t)s AND user_id = %(u)s) AS n",
        {"t": s.tenant_id, "u": s.user_id, "sc": f"user:{s.user_id}"})


def _email(s: Subject) -> str:
    return (s.email or "").lower()


async def purge_handoffs_user(s: Subject) -> int:
    async with db.system_conn() as conn:
        return (await conn.execute(
            "UPDATE connector_handoff SET requester_user_id = NULL, requester_email = %s "
            "WHERE tenant_id = %s AND (requester_user_id = %s OR lower(requester_email) = %s)",
            (erased_ref(s.tenant_id, _email(s)), s.tenant_id, s.user_id, _email(s)))).rowcount


async def verify_handoffs_user(s: Subject) -> int:
    return await _one(
        "SELECT count(*) FROM connector_handoff WHERE tenant_id = %s AND (requester_user_id = %s "
        "OR lower(requester_email) = %s)", (s.tenant_id, s.user_id, _email(s)))


async def purge_account_user(s: Subject) -> int:
    n = 0
    async with db.system_conn() as conn:
        n += (await conn.execute("DELETE FROM api_key WHERE tenant_id = %s AND user_id = %s",
                                 (s.tenant_id, s.user_id))).rowcount
        n += (await conn.execute("DELETE FROM group_membership WHERE tenant_id = %s AND lower(user_email) = %s",
                                 (s.tenant_id, _email(s)))).rowcount
        n += (await conn.execute("DELETE FROM app_user WHERE tenant_id = %s AND id = %s",
                                 (s.tenant_id, s.user_id))).rowcount
        # the local identity-graph principal; a directory-sourced one belongs to the IdP and is erased there
        n += (await conn.execute(
            "DELETE FROM principal p WHERE p.tenant_id = %s AND p.key = %s AND p.source = 'local' "
            "AND NOT EXISTS (SELECT 1 FROM principal_alias a WHERE a.principal_id = p.id)",
            (s.tenant_id, f"user:{_email(s)}"))).rowcount
    return n


async def verify_account_user(s: Subject) -> int:
    return await _one(
        """SELECT (SELECT count(*) FROM app_user WHERE tenant_id = %(t)s AND id = %(u)s)
                + (SELECT count(*) FROM api_key WHERE tenant_id = %(t)s AND user_id = %(u)s)
                + (SELECT count(*) FROM group_membership WHERE tenant_id = %(t)s AND lower(user_email) = %(e)s)
                + (SELECT count(*) FROM principal p WHERE p.tenant_id = %(t)s AND p.key = %(k)s AND p.source = 'local'
                   AND NOT EXISTS (SELECT 1 FROM principal_alias a WHERE a.principal_id = p.id)) AS n""",
        {"t": s.tenant_id, "u": s.user_id, "e": _email(s), "k": f"user:{_email(s)}"})


async def purge_caches_user(s: Subject) -> int:
    """In-process ACL caches of this process (other processes: entries expire within acl.SETS_TTL_S, and the
    principal cache is keyed by the identity epoch, which the principal deletion bumps). They hold principal keys
    and acl_set ids, never content."""
    from agentsearch import acl
    key = f"user:{_email(s)}"
    gone = [k for k in list(acl._sets_cache) if k[0] == s.tenant_id and key in k[1]]
    for k in gone:
        acl._sets_cache.pop(k, None)
    return len(gone)


# ---------------------------------------------------------------- registration

register(Store("valkey_run_streams", "stream", 5, purge_document=purge_streams_doc,
               verify_document=verify_streams_doc, purge_user=purge_streams_user, verify_user=verify_streams_user,
               note="run event streams in Valkey (24 h TTL)"))
register(Store("runs", "table", 10, doc_tables=("run", "run_event", "run_retrieval", "verification"),
               user_tables=("run", "run_event", "run_retrieval", "chat_session", "verification"),
               purge_document=purge_runs_doc, verify_document=verify_runs_doc, purge_user=purge_runs_user,
               verify_user=verify_runs_user, note="answers, citations, excerpts, transcripts, chat history"))
register(table_store("monitor_event", "monitor_event", order=20, note="monitor matches and notifications"))
register(Store("monitors", "table", 20, user_tables=("monitor", "monitor_event"), purge_user=purge_monitors_user,
               verify_user=verify_monitors_user))
register(Store("access_log", "audit", 25, doc_tables=("access_log",), user_tables=("access_log",),
               purge_document=audit_redact.redact_document, verify_document=audit_redact.remaining_document,
               purge_user=audit_redact.redact_user, verify_user=audit_redact.remaining_user,
               note="redacted in place, never deleted (audit_redact.py)"))
register(Store("tasks", "table", 30, doc_tables=("task",), purge_document=purge_tasks_doc,
               verify_document=verify_tasks_doc, note="task payloads, results and checkpoints"))
register(Store("connector_state", "table", 35, doc_tables=("connector", "connector_skip", "sync_run"),
               purge_document=purge_connector_doc, verify_document=verify_connector_doc,
               note="connector checkpoint, skipped files, sync run errors"))
register(Store("budgets", "table", 35, user_tables=("budget", "budget_reservation"), purge_user=purge_budget_user,
               verify_user=verify_budget_user))
register(Store("connector_handoffs", "table", 35, user_tables=("connector_handoff",),
               purge_user=purge_handoffs_user, verify_user=verify_handoffs_user,
               note="requester pseudonymised; the handoff stays for the connector's history"))
register(Store("object_store", "blob", 40, purge_document=purge_blobs_doc, verify_document=verify_blobs_doc,
               note="raw text copies and staged sync batches"))
register(Store("opensearch", "index", 50, purge_document=purge_opensearch_doc,
               verify_document=verify_opensearch_doc, note="scale-profile projection, when configured"))
register(Store("document", "table", 60, doc_tables=DOC_ROW_TABLES, purge_document=purge_document_rows,
               verify_document=verify_document_rows, note="document, text, chunks, ACL, Postgres projection"))
register(Store("account", "table", 70, user_tables=("app_user", "api_key", "group_membership", "principal"),
               purge_user=purge_account_user, verify_user=verify_account_user,
               note="account, keys and sessions, group memberships, local principal"))
register(Store("acl_caches", "cache", 80, purge_user=purge_caches_user, note="in-process; TTL-bounded elsewhere"))
