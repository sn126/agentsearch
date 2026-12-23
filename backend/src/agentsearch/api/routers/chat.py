"""Chat API. One active turn per session: the singleton key of the run's task (`chat:<session_id>`)
is the authority; chat_session.active_run_id mirrors it for readers."""
import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from agentsearch import audit, db, runlog
from agentsearch.agent.redaction import redact
from agentsearch.api import models as m
from agentsearch.auth import require_scope
from agentsearch.llm import budget
from agentsearch.runerrors import error_obj
from agentsearch.sourceinfo import doc_labels, enrich_basis, web_url
from agentsearch.tenancy import budget_402
from agentsearch.types import Principal

router = APIRouter(tags=["chat"], responses=m.errors(401, 403, 422))
log = logging.getLogger(__name__)
STALE_AFTER = timedelta(seconds=30)


class SessionCreate(BaseModel):
    title: str = ""


class MessageCreate(BaseModel):
    message: str = Field(min_length=1, max_length=20000)
    tier: Literal["lite", "base", "core", "pro"] = "base"
    connector_ids: list[str] | None = None
    mode: Literal["auto", "quick", "research"] = Field(
        default="auto", description="auto: quick answer for look-ups, the research loop for lists, counts, totals, "
                                    "joins and follow-ups; quick / research force a path (Research deeper).")


class FirstMessage(MessageCreate):
    session_id: str | None = Field(default=None, description="omit to start a new session with this message")


def _busy() -> HTTPException:
    return HTTPException(409, detail={"code": "run_active", "message": "a run is already active in this session"})


async def _session(conn, p: Principal, session_id: str, lock: bool = False) -> dict:
    try:
        sid = UUID(session_id)
    except ValueError:
        raise HTTPException(404, detail={"code": "not_found", "message": "session not found"}) from None
    row = await (await conn.execute(
        "SELECT * FROM chat_session WHERE id = %s AND user_id = %s" + (" FOR UPDATE" if lock else ""),
        (sid, p.user_id))).fetchone()
    if row is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "session not found"})
    return row


class SessionRename(BaseModel):
    title: str = Field(min_length=1, max_length=200)


def _encode_cursor(updated_at: datetime, sid: UUID) -> str:
    return base64.urlsafe_b64encode(f"{updated_at.isoformat()}|{sid}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        ts, sid = raw.split("|")
        return datetime.fromisoformat(ts), UUID(sid)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(422, detail={"code": "invalid_request", "message": "invalid cursor"}) from None


@router.get("/v1/chat/sessions", response_model=m.SessionList)
async def list_sessions(limit: int = Query(30, ge=1, le=100), cursor: str | None = None,
                        p: Principal = Depends(require_scope("chat"))):
    """The caller's own chat sessions, most recently active first. Sessions are private to their creator:
    admins do not see other people's. Sessions that never got a question are hidden once they are an hour old
    (leftovers from before sessions were created on the first message); a fresh empty one still lists."""
    where = ("s.user_id = %s AND (EXISTS (SELECT 1 FROM run r WHERE r.session_id = s.id)"
             " OR s.active_run_id IS NOT NULL OR s.created_at > now() - interval '1 hour')")
    args = [p.user_id]
    if cursor:
        ts, sid = _decode_cursor(cursor)
        where += " AND (s.updated_at, s.id) < (%s, %s)"
        args += [ts, sid]
    async with db.tenant_conn(p.tenant_id) as conn:
        rows = await (await conn.execute(
            f"""SELECT s.id, s.title, s.active_run_id, s.created_at, s.updated_at,
                       (SELECT count(*) FROM run r WHERE r.session_id = s.id) AS runs,
                       (SELECT r.input->>'message' FROM run r WHERE r.session_id = s.id
                         ORDER BY r.created_at DESC LIMIT 1) AS last_q
                FROM chat_session s WHERE {where} ORDER BY s.updated_at DESC, s.id DESC LIMIT %s""",
            (*args, limit + 1))).fetchall()
    page = rows[:limit]
    return {"sessions": [{"id": str(r["id"]), "title": r["title"],
                          "active_run_id": str(r["active_run_id"]) if r["active_run_id"] else None,
                          "created_at": r["created_at"], "updated_at": r["updated_at"],
                          "message_count": 2 * r["runs"], "last_message_preview": (r["last_q"] or "")[:140]}
                         for r in page],
            "next_cursor": _encode_cursor(page[-1]["updated_at"], page[-1]["id"]) if len(rows) > limit else None}


@router.patch("/v1/chat/sessions/{session_id}", response_model=m.SessionRenamed, responses=m.errors(404))
async def rename_session(session_id: str, body: SessionRename, p: Principal = Depends(require_scope("chat"))):
    title = body.title.strip()
    if not title:
        raise HTTPException(422, detail={"code": "invalid_request", "message": "title must not be blank"})
    async with db.tenant_conn(p.tenant_id) as conn:
        s = await _session(conn, p, session_id)
        await conn.execute("UPDATE chat_session SET title = %s WHERE id = %s", (title, s["id"]))
    return {"id": str(s["id"]), "title": title}


@router.delete("/v1/chat/sessions/{session_id}", status_code=204, responses=m.errors(404, 409))
async def delete_session(session_id: str, p: Principal = Depends(require_scope("chat"))):
    """Delete a session with its runs and events. Audit rows about past reads are kept."""
    async with db.tenant_conn(p.tenant_id) as conn:
        s = await _session(conn, p, session_id, lock=True)
        if s["active_run_id"] and await _active_is_live(conn, s["active_run_id"]):
            raise _busy()
        await conn.execute("DELETE FROM chat_session WHERE id = %s", (s["id"],))
    return Response(status_code=204)


@router.post("/v1/chat/sessions", status_code=201, response_model=m.SessionOut)
async def create_session(body: SessionCreate | None = None, p: Principal = Depends(require_scope("chat"))):
    async with db.tenant_conn(p.tenant_id) as conn:
        row = await (await conn.execute(
            """INSERT INTO chat_session (tenant_id, user_id, title) VALUES (%s, %s, %s)
               RETURNING id, title, active_run_id, created_at""",
            (p.tenant_id, p.user_id, (body.title if body else "")))).fetchone()
    return {"id": str(row["id"]), "title": row["title"], "active_run_id": None, "created_at": row["created_at"],
            "messages": []}


@router.get("/v1/chat/sessions/{session_id}", response_model=m.SessionOut, responses=m.errors(404))
async def get_session(session_id: str, p: Principal = Depends(require_scope("chat"))):
    async with db.tenant_conn(p.tenant_id) as conn:
        s = await _session(conn, p, session_id)
        runs = await (await conn.execute(
            "SELECT * FROM run WHERE session_id = %s AND user_id = %s ORDER BY created_at",
            (s["id"], p.user_id))).fetchall()
        messages = []
        for r in runs:
            messages.append({"role": "user", "run_id": str(r["id"]), "content": (r["input"] or {}).get("message", ""),
                             "created_at": r["created_at"]})
            output, basis, report = await redact(conn, p, r["output"], r["basis"])
            await enrich_basis(conn, basis)
            messages.append({"role": "assistant", "run_id": str(r["id"]), "status": r["status"], "tier": r["tier"],
                             "content": (output or {}).get("answer"), "basis": basis, "redaction": report,
                             "error": error_obj(r["error"]), "cost_usd": float(r["cost_usd"] or 0),
                             "created_at": r["created_at"], "finished_at": r["finished_at"],
                             "limit_reached": bool((r["output"] or {}).get("limit_reached")),
                             "path": (r["output"] or {}).get("path") or (r["input"] or {}).get("path")})
    docs = [c["doc_id"] for msg in messages for fb in (msg.get("basis") or {}).values()
            for c in fb.get("citations") or [] if not c.get("redacted")]
    if runs:  # reading a session shows the answers (and their citations) of its runs
        audit.log_access(p, "run_read", run_id=runs[-1]["id"], doc_ids=docs,
                         denied_count=sum((msg.get("redaction") or {}).get("unreadable_citations", 0)
                                          for msg in messages))
    return {"id": str(s["id"]), "title": s["title"],
            "active_run_id": str(s["active_run_id"]) if s["active_run_id"] else None,
            "created_at": s["created_at"], "updated_at": s["updated_at"], "messages": messages}


async def _active_is_live(conn, run_id) -> bool:
    """Is the session's active run still live? Terminal runs, and runs without a live task after a grace period
    (e.g. started by Temporal before the cutover), are stale and get closed."""
    from agentsearch.workflows import runs

    r = await (await conn.execute("SELECT tenant_id, status, workflow_id, created_at FROM run WHERE id = %s",
                                  (run_id,))).fetchone()
    if r is None or r["status"] in ("completed", "failed", "cancelled"):
        return False
    if datetime.now(UTC) - r["created_at"] < STALE_AFTER or await runs.is_live(conn, run_id):
        return True
    log.info("active run %s has no live task", run_id)
    from agentsearch.workflows.run_reaper import close_run

    # closes the run in this transaction, releases its budget and appends the terminal event for watchers
    await close_run(r["tenant_id"], run_id, "abandoned", conn=conn)
    return False


@router.post("/v1/chat/sessions/{session_id}/messages", status_code=202, response_model=m.MessageAccepted,
             responses=m.errors(402, 404, 409, 503))
async def post_message(session_id: str, body: MessageCreate, p: Principal = Depends(require_scope("chat"))):
    """Start a chat turn. The response already carries the instant sources (one search on the message, as the
    caller, no LLM call) and the chosen path; the answer streams on GET /v1/runs/{run_id}/events."""
    return await _start_turn(p, body, session_id)


@router.post("/v1/chat/messages", status_code=202, response_model=m.MessageAccepted,
             responses=m.errors(402, 404, 409, 503))
async def post_first_message(body: FirstMessage, p: Principal = Depends(require_scope("chat"))):
    """As POST /v1/chat/sessions/{id}/messages, and without `session_id` it also creates the session (titled by the
    message): a new question costs one round trip."""
    return await _start_turn(p, body, body.session_id)


async def _start_turn(p: Principal, body: MessageCreate, session_id: str | None) -> dict:
    from agentsearch import tracing
    from agentsearch.agent import fastpath
    from agentsearch.llm.tiers import TIERS
    from agentsearch.tasks.queue import AlreadyActive
    from agentsearch.workflows import runs
    from agentsearch.workflows.chat import workflow_id_for

    run_id = uuid4()
    # The instant search runs before the session lock is taken (it needs only the caller and the message).
    with tracing.span("chat.instant_search", **{"agentsearch.run_id": str(run_id)}):
        inst = await fastpath.instant_search(p, body.message, body.connector_ids, TIERS[body.tier].max_sources)
    async with db.tenant_conn(p.tenant_id) as conn:
        if session_id is None:
            s = await (await conn.execute(
                """INSERT INTO chat_session (tenant_id, user_id, title) VALUES (%s, %s, %s)
                   RETURNING id, title, active_run_id""", (p.tenant_id, p.user_id, body.message[:80]))).fetchone()
            has_history = False
        else:
            s = await _session(conn, p, session_id, lock=True)  # serializes concurrent sends on this session
            if s["active_run_id"] and await _active_is_live(conn, s["active_run_id"]):
                raise _busy()
            has_history = (await (await conn.execute(
                "SELECT EXISTS (SELECT 1 FROM run WHERE session_id = %s) AS h", (s["id"],))).fetchone())["h"]
        try:  # fail up front instead of starting a run that cannot be paid for
            await budget.check_affordable(p.tenant_id, p.user_id, body.tier)
        except budget.BudgetExhausted as e:
            raise budget_402(e) from None
        route = fastpath.classify(body.message, has_history, body.mode)
        if route.path == "quick" and inst.error:
            route = fastpath.Route("research", "search_unavailable")
        wf_id = workflow_id_for(str(s["id"]))
        await conn.execute(
            """INSERT INTO run (id, tenant_id, user_id, kind, session_id, tier, status, input, workflow_id,
                                key_id, request_id)
               VALUES (%s, %s, %s, 'chat', %s, %s, 'queued', %s, %s, %s, %s)""",
            (run_id, p.tenant_id, p.user_id, s["id"], body.tier,
             json.dumps({"message": body.message, "connector_ids": body.connector_ids, "mode": body.mode,
                         "path": route.path, "reason": route.reason}), wf_id,
             p.key_id, audit.request_id_var.get()))
        await conn.execute("UPDATE chat_session SET active_run_id = %s, updated_at = now() WHERE id = %s",
                           (run_id, s["id"]))
        if not s["title"]:
            await conn.execute("UPDATE chat_session SET title = %s WHERE id = %s", (body.message[:80], s["id"]))
        n = len(inst.sources)
        inp = {"run_id": str(run_id), "tenant_id": str(p.tenant_id), "user_id": str(p.user_id),
               "session_id": str(s["id"]), "message": body.message, "tier": body.tier,
               "connector_ids": body.connector_ids, "path": route.path, "reason": route.reason,
               "sources": inst.sources, "counters": {"sources_considered": n, "sources_read": n},
               "index_generation": inst.index_generation}
        if inst.sources:
            async with conn.cursor() as cur:
                await cur.executemany(
                    """INSERT INTO run_retrieval (tenant_id, run_id, chunk_id, role, doc_id, doc_version)
                       VALUES (%s, %s, %s, 'candidate', %s, %s) ON CONFLICT DO NOTHING""",
                    [(p.tenant_id, run_id, ch, x["doc_id"], x["doc_version"]) for x in inst.sources
                     for ch in x["chunk_ids"]])
        labels = await doc_labels(conn, [x["doc_id"] for x in inst.sources])
        try:  # same transaction as the run row: the run exists exactly when its task does
            async with conn.transaction():
                await runs.enqueue_chat(conn, p.tenant_id, inp)
        except AlreadyActive:  # a turn of this session is still queued or running (e.g. being finalized)
            raise _busy() from None
        # Before the commit: the worker cannot claim the task yet, so these come first in the run's event log.
        await _instant_events(run_id, body.message, route, inst)
    shown = [{**{k: x[k] for k in fastpath.SOURCE_KEYS}, "uri": web_url(x.get("uri")), **labels.get(x["doc_id"], {})}
             for x in inst.sources]
    if shown:  # the response shows these documents (the run's event stream audits its own reads)
        audit.log_access(p, "chat", query=body.message, run_id=run_id, doc_ids=[x["doc_id"] for x in shown],
                         denied_count=int(inst.stats.get("acl_dropped", 0)))
    return {"run_id": str(run_id), "session_id": str(s["id"]), "path": route.path, "reason": route.reason,
            "sources": shown, "search_ms": inst.duration_ms}


async def _instant_events(run_id, message: str, route, inst) -> None:
    """The run's first events: queued, the routing decision, and the instant search as a step-0 search tool call
    (so the trace, the timing breakdown and replays show it like any other search)."""
    await runlog.append(run_id, "state", {"state": "queued"})
    await runlog.append(run_id, "state", {"state": "routing", "path": route.path, "reason": route.reason})
    tid = f"instant_{run_id}"
    await runlog.append(run_id, "tool_call", {"id": tid, "name": "search", "step": 0,
                                              "input": {"objective": message[:1000], "mode": "fast"}})
    for x in inst.sources:
        await runlog.append(run_id, "source", {k: x[k] for k in ("sid", "doc_id", "doc_version", "chunk_ids",
                                                                 "title", "uri", "excerpt")})
    ev = {"id": tid, "name": "search", "sids": [x["sid"] for x in inst.sources], "omitted": 0, "step": 0,
          "duration_ms": inst.duration_ms, "instant": True}
    if inst.timings_ms:
        ev["timing"] = inst.timings_ms
    if inst.error:
        ev["error"] = "search_unavailable"
    await runlog.append(run_id, "tool_result", ev)
    n = len(inst.sources)
    await runlog.append(run_id, "progress", {"sources_considered": n, "sources_read": n, "sources_listed": 0,
                                             "step": 0})


