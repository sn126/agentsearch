"""Runs API: read a run (redacted for the caller), stream its events (SSE, resumable), cancel.
Runs are visible only to their owner in the MVP."""
import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from psycopg import AsyncConnection
from sse_starlette.event import ServerSentEvent
from sse_starlette.sse import EventSourceResponse

from agentsearch import acl, audit, db, runlog
from agentsearch.agent.redaction import apply_redaction, redact
from agentsearch.api import models as m
from agentsearch.auth import require_scope
from agentsearch.runerrors import error_obj
from agentsearch.sourceinfo import doc_labels, enrich_basis, web_url
from agentsearch.types import Principal, RunEvent

router = APIRouter(tags=["runs"], responses=m.errors(401, 403, 404, 422))
TERMINAL = ("completed", "failed", "cancelled")
KEEPALIVE_MS = 15000
STATUS_POLL_MS = 5000  # while following a live run, re-check its status this often (and send a keepalive)


def not_found(what: str = "run") -> HTTPException:
    return HTTPException(404, detail={"code": "not_found", "message": f"{what} not found"})


async def load_run(conn: AsyncConnection, p: Principal, run_id: UUID | str) -> dict[str, Any]:
    try:
        rid = UUID(str(run_id))
    except ValueError:
        raise not_found() from None
    row = await (await conn.execute("SELECT * FROM run WHERE id = %s AND user_id = %s", (rid, p.user_id))).fetchone()
    if row is None:
        raise not_found()
    return row


async def run_view(conn: AsyncConnection, p: Principal, row: dict[str, Any]) -> dict[str, Any]:
    output, basis, report = await redact(conn, p, row["output"], row["basis"])
    await enrich_basis(conn, basis)
    return {
        "id": str(row["id"]), "kind": row["kind"], "session_id": str(row["session_id"]) if row["session_id"] else None,
        "parent_run_id": str(row["parent_run_id"]) if row.get("parent_run_id") else None,
        "tier": row["tier"], "status": row["status"], "input": row["input"], "output": output, "basis": basis,
        "redaction": report, "cost_usd": float(row["cost_usd"] or 0), "error": error_obj(row["error"]),
        "index_generation": row["index_generation"], "created_at": row["created_at"],
        "finished_at": row["finished_at"],
    }


def returned_docs(basis: dict[str, Any] | None) -> list[str]:
    """Documents a (redacted) basis actually shows the reader: cited and not redacted."""
    return [c["doc_id"] for fb in (basis or {}).values() for c in fb.get("citations") or []
            if not c.get("redacted")]


@router.get("/v1/runs/{run_id}", response_model=m.RunOut)
async def get_run(run_id: str, p: Principal = Depends(require_scope("research", "chat")),
                  debug: bool = Query(default=False, description="Tenant admins only: add `timing`, the run's "
                                                                  "per-phase latency breakdown.")):
    if debug and (p.role != "admin" or p.kind != "human"):
        raise HTTPException(403, detail={"code": "forbidden", "message": "debug=1 needs the tenant admin role"})
    async with db.tenant_conn(p.tenant_id) as conn:
        row = await load_run(conn, p, run_id)
        view = await run_view(conn, p, row)
    if debug:
        from agentsearch import timing
        view["timing"] = timing.breakdown(await runlog.read(p.tenant_id, str(row["id"]), 0), row["created_at"])
    audit.log_access(p, "run_read", run_id=row["id"], doc_ids=returned_docs(view["basis"]),
                     denied_count=view["redaction"]["unreadable_citations"])
    return view


# ---------------------------------------------------------------- events (SSE)


class EventRedactor:
    """Applies read-time redaction to replayed events: unreadable sources lose their text; when the stored
    result has redacted fields, the streamed text that produced them is blanked too."""

    def __init__(self, p: Principal, row: dict[str, Any]):
        self.p, self.row = p, row
        self.readable: dict[str, bool] = {}
        self.blank_channels: set[str] = set()

    async def _check(self, doc_ids: list[str]) -> None:
        todo = [d for d in dict.fromkeys(doc_ids) if d not in self.readable]
        if not todo:
            return
        async with db.tenant_conn(self.p.tenant_id) as conn:
            ok = await acl.readable_docs(conn, self.p, todo)
        for d in todo:
            self.readable[d] = d in ok

    async def prepare(self, events: list) -> None:
        """For finished runs: decide up front which text channels must be blanked."""
        if self.row["status"] not in TERMINAL:
            return
        docs = [e.data.get("doc_id") for e in events if e.type == "source" and e.data.get("doc_id")]
        basis = self.row["basis"] or {}
        docs += [c["doc_id"] for fb in basis.values() for c in fb.get("citations") or []]
        await self._check(docs)
        _o, _b, report = apply_redaction(self.row["output"], basis, {d for d, ok in self.readable.items() if ok})
        if report["redacted_fields"]:
            self.blank_channels |= {"answer", "output"}
        if not all(self.readable.values()):
            self.blank_channels.add("notes")

    async def apply(self, ev) -> dict[str, Any]:
        data = await self._apply(ev)
        if ev.type in ("final", "error") and "error" in data:
            data = {**data, "error": error_obj(data["error"])}  # older events stored the bare code
        if ev.type in ("final", "error") and "timing" in data:  # debug data: GET /v1/runs/{id}?debug=1 (admins)
            data = {k: v for k, v in data.items() if k != "timing"}
        return data

    async def _apply(self, ev) -> dict[str, Any]:
        data = ev.data
        if ev.type == "source" and data.get("doc_id"):
            await self._check([data["doc_id"]])
            if not self.readable[data["doc_id"]]:
                data = {"sid": data.get("sid"), "redacted": True, "reason": "access_changed"}
            else:
                data = {**data, "uri": web_url(data.get("uri")), **await self._labels(data["doc_id"])}
        elif ev.type == "delta" and data.get("channel", "answer") in self.blank_channels:
            data = {**data, "text": "", "redacted": True}
        elif ev.type in ("final", "error") and (data.get("basis") or data.get("output")):
            basis = data.get("basis") or {}
            await self._check([c["doc_id"] for fb in basis.values() for c in fb.get("citations") or []])
            out, b, report = apply_redaction(data.get("output"), basis or None,
                                             {d for d, ok in self.readable.items() if ok})
            async with db.tenant_conn(self.p.tenant_id) as conn:
                await enrich_basis(conn, b)
            data = {**data, "output": out, "basis": b, "redaction": report}
        return data

    async def _labels(self, doc_id: str) -> dict[str, Any]:
        async with db.tenant_conn(self.p.tenant_id) as conn:
            return (await doc_labels(conn, [doc_id])).get(doc_id, {})


def _sse(ev, data: dict[str, Any]) -> ServerSentEvent:
    return ServerSentEvent(id=str(ev.seq), event=ev.type, data=json.dumps(data, default=str))


@router.get("/v1/runs/{run_id}/events", response_class=EventSourceResponse, responses={
    200: {"description": "Server-sent events: state, delta, source, step, final, error. Resume with Last-Event-ID "
                         "or ?after=<seq>.", "content": {"text/event-stream": {"schema": {"type": "string"}}}}})
async def run_events(run_id: str, p: Principal = Depends(require_scope("research", "chat")),
                     last_event_id: str | None = Header(default=None),
                     after: int | None = Query(default=None, ge=0)):
    async with db.tenant_conn(p.tenant_id) as conn:
        row = await load_run(conn, p, run_id)
    try:
        start = int(last_event_id) if last_event_id else (after or 0)
    except ValueError:
        start = after or 0
    rid = str(row["id"])
    red = EventRedactor(p, row)

    shown: list[str] = []
    denied = 0

    async def emit(ev):
        nonlocal denied
        data = await red.apply(ev)
        if ev.type == "source":
            if data.get("redacted"):
                denied += 1
            elif data.get("doc_id"):
                shown.append(data["doc_id"])
        elif ev.type in ("final", "error"):
            shown.extend(returned_docs(data.get("basis")))
        return _sse(ev, data)

    async def fresh_row() -> dict[str, Any]:
        async with db.tenant_conn(p.tenant_id) as conn:
            return await load_run(conn, p, rid)

    async def ended() -> bool:
        return (await fresh_row())["status"] in TERMINAL

    def synthetic_terminal(r: dict[str, Any], last_seq: int):
        """A run that ended without a terminal event (its workflow was killed): close the stream with one built
        from the run row, so clients stop waiting."""
        type_, data = runlog.terminal_event(r["status"], r["output"], r["basis"], float(r["cost_usd"] or 0),
                                            r["error"] or ("abandoned" if r["status"] == "failed" else None))
        return RunEvent(seq=last_seq + 1, type=type_, data=data)

    async def gen():
        nonlocal red
        try:
            if row["status"] in TERMINAL:
                evs = await runlog.read(p.tenant_id, rid, 0)
                if not evs or evs[-1].type not in runlog.TERMINAL_TYPES:
                    evs.append(synthetic_terminal(row, evs[-1].seq if evs else 0))
                await red.prepare(evs)
                for ev in evs:
                    if ev.seq > start:
                        yield await emit(ev)
                return
            last, done = start, False
            async for ev in runlog.follow(p.tenant_id, rid, start, block_ms=STATUS_POLL_MS, stop_check=ended):
                if ev is None:
                    yield ServerSentEvent(comment="keepalive")
                    continue
                last, done = ev.seq, ev.type in runlog.TERMINAL_TYPES
                yield await emit(ev)
            if not done:  # follow stopped because the run ended without a terminal event
                r = await fresh_row()
                red = EventRedactor(p, r)
                evs = [e for e in await runlog.read(p.tenant_id, rid, last)]
                if not evs or evs[-1].type not in runlog.TERMINAL_TYPES:
                    evs.append(synthetic_terminal(r, evs[-1].seq if evs else last))
                await red.prepare(evs)
                for ev in evs:
                    yield await emit(ev)
        finally:  # the documents actually streamed, even if the client hung up part-way
            audit.log_access(p, "run_read", run_id=rid, doc_ids=shown, denied_count=denied)

    return EventSourceResponse(gen(), ping=KEEPALIVE_MS // 1000, headers={"cache-control": "no-cache",
                                                                           "x-accel-buffering": "no"})


# ---------------------------------------------------------------- cancel


@router.post("/v1/runs/{run_id}/cancel", status_code=202, response_model=m.RunCancelled,
             responses=m.errors(409))
async def cancel_run(run_id: str, p: Principal = Depends(require_scope("research", "chat"))):
    from agentsearch.workflows import runs

    async with db.tenant_conn(p.tenant_id) as conn:
        row = await load_run(conn, p, run_id)
        if row["status"] in TERMINAL:
            raise HTTPException(409, detail={"code": "not_running", "message": f"run is {row['status']}"})
        # an escalation child runs inside its parent's task: stopping it means stopping the parent run
        target = row["parent_run_id"] or row["id"]
        if not await runs.cancel(conn, target):
            raise HTTPException(409, detail={"code": "not_running", "message": "the run has no live task"})
    return {"run_id": str(row["id"]), "status": "cancelling"}
