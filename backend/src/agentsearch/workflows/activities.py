"""Agent activities. All I/O for ChatTurnWorkflow / ResearchWorkflow lives here; the run's task calls them by name
in-process (tasks/activity.py) with a retry policy.

Payloads are plain JSON dicts (they are also what a run's checkpoint stores). Heavy modules are imported inside
the functions so this module imports cleanly (and cheaply) everywhere.
"""
import inspect
import json
import re
import time
from typing import Any
from uuid import UUID

from agentsearch.tasks import activity
from agentsearch.tasks.activity import ApplicationError

HISTORY_TURNS = 10
_CITE = re.compile(r" ?\[S\d+\]")


async def _maybe(v):
    return await v if inspect.isawaitable(v) else v


async def _with_heartbeats(coro, every_s: float = 1.0):
    """Heartbeat while `coro` runs (records liveness for the run's task)."""
    import asyncio

    async def tick():
        while True:
            activity.heartbeat()
            await asyncio.sleep(every_s)

    t = asyncio.create_task(tick())
    try:
        return await coro
    finally:
        t.cancel()


# ---------------------------------------------------------------- start


@activity.defn(name="agent_start_run")
async def start_run(ctx: dict[str, Any]) -> dict[str, Any]:
    """Mark the run running, reserve the tier budget (idempotent per run), load chat history.
    -> {ok, reservation_id?, amount_usd?, error?, history: [...]}"""
    from agentsearch import db, runlog
    from agentsearch.llm import client as llm

    tid, run_id = ctx["tenant_id"], ctx["run_id"]
    async with db.tenant_conn(tid) as conn:
        await conn.execute("UPDATE run SET status = 'running' WHERE id = %s AND status = 'queued'", (run_id,))
        existing = await (await conn.execute(
            "SELECT id, amount_usd FROM budget_reservation WHERE run_id = %s AND status = 'open' "
            "ORDER BY created_at LIMIT 1", (run_id,))).fetchone()
    await runlog.append(run_id, "state", {"state": "running"})
    if existing:
        res = {"reservation_id": str(existing["id"]), "amount_usd": float(existing["amount_usd"])}
    else:
        from agentsearch.llm.budget import BudgetExhausted
        try:
            r = await llm.reserve(run_id, tid, ctx["user_id"], ctx["tier"])
        except BudgetExhausted as e:
            return {"ok": False, "error": "budget_exhausted", "message": str(e), "history": []}
        res = {"reservation_id": str(r.id), "amount_usd": float(r.amount_usd)}
    history = await _chat_history(ctx) if ctx.get("kind") == "chat" and ctx.get("session_id") else []
    return {"ok": True, **res, "history": history}


async def _chat_history(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Previous turns of the session as plain text messages, redacted for the user *now*."""
    from agentsearch import db
    from agentsearch.agent.redaction import redact
    from agentsearch.auth import principal_for_user

    p = await principal_for_user(UUID(ctx["tenant_id"]), UUID(ctx["user_id"]))
    msgs: list[dict[str, Any]] = []
    async with db.tenant_conn(ctx["tenant_id"]) as conn:
        rows = await (await conn.execute(
            """SELECT input, output, basis FROM run WHERE session_id = %s AND id <> %s AND kind = 'chat'
               AND status IN ('completed', 'cancelled') AND output IS NOT NULL
               ORDER BY created_at DESC LIMIT %s""",
            (ctx["session_id"], ctx["run_id"], HISTORY_TURNS))).fetchall()
        for r in reversed(rows):
            out, _b, _rep = await redact(conn, p, r["output"], r["basis"])
            ans = (out or {}).get("answer")
            if isinstance(ans, dict):
                ans = "[answer withheld: access to its sources changed]"
            msgs.append({"role": "user", "content": str((r["input"] or {}).get("message", ""))})
            # old [Sn] markers would point at the wrong sources in this turn's numbering
            msgs.append({"role": "assistant", "content": _CITE.sub("", str(ans or "")).strip()})
    return msgs


# ---------------------------------------------------------------- llm + tools


@activity.defn(name="agent_llm_step")
async def llm_step(p: dict[str, Any]) -> dict[str, Any]:
    from agentsearch.agent.loop import LLMStepError, run_step

    try:
        return await _with_heartbeats(run_step(p))
    except LLMStepError as e:
        raise ApplicationError(str(e), type=e.code, non_retryable=not e.retryable) from e


@activity.defn(name="agent_tool_call")
async def tool_call(p: dict[str, Any]) -> dict[str, Any]:
    from agentsearch.agent.tools import execute_tool

    return await _with_heartbeats(execute_tool(p["ctx"], p["tool_use"], p.get("sources") or [],
                                               p.get("counters") or {}, p.get("step", 0)))


QUICK_TEXT_CHARS = 200_000  # passages are chosen from at most this much of a document's stored text


@activity.defn(name="agent_quick_context")
async def quick_context(p: dict[str, Any]) -> dict[str, Any]:
    """The quick answer's passages: the stored text of the top instant sources, read through retrieval.extract as
    the run's principal (recomputed now, so its authoritative ACL check applies again), and the sentences most
    related to the question. A source that is no longer readable keeps only its search excerpt.
    p: ctx, question, sources -> {sources}"""
    from agentsearch.agent import fastpath
    from agentsearch.agent.tools import DEPS
    from agentsearch.types import ExtractRequest

    ctx, sources = p["ctx"], p.get("sources") or []
    top = [s["doc_id"] for s in sources[: fastpath.CONTEXT_DOCS]]
    if not top:
        return {"sources": sources}
    principal = await DEPS.principal(ctx["tenant_id"], ctx["user_id"])
    results = await DEPS.extract(principal, ExtractRequest(doc_ids=top, full=True))
    texts = {r.doc_id: (r.content or "")[:QUICK_TEXT_CHARS] for r in results if r.status == "ok"}
    readable = {r.doc_id for r in results if r.status == "ok"}
    # a top source the user can no longer read (access changed since the search) is dropped from the context
    kept = [s for s in sources if s["doc_id"] in readable or s["doc_id"] not in top]
    return {"sources": fastpath.context_sources(kept, texts, p.get("question") or "")}


# ---------------------------------------------------------------- verification (core+)


@activity.defn(name="agent_verify_sources")
async def verify_sources(p: dict[str, Any]) -> dict[str, Any]:
    """Ask each source's connector whether the user can still read it. -> {dropped: [sid], results: [...]}.
    denied/missing drop the source; denied also triggers a full resync of the connector (MVP)."""
    from agentsearch import db, runlog
    from agentsearch.auth import principal_for_user

    t0 = time.perf_counter()
    ctx, cands = p["ctx"], p["sources"]
    if not cands:
        return {"dropped": [], "results": []}
    tid = ctx["tenant_id"]
    email = (await principal_for_user(UUID(tid), UUID(ctx["user_id"]))).email
    async with db.tenant_conn(tid) as conn:
        rows = await (await conn.execute(
            """SELECT d.id, d.source_id, d.connector_id, c.kind, c.name, c.config FROM document d
               JOIN connector c ON c.id = d.connector_id WHERE d.id = ANY(%s)""",
            ([s["doc_id"] for s in cands],))).fetchall()
    meta = {r["id"]: r for r in rows}
    results, dropped, resync = [], [], set()
    for s in cands:
        m = meta.get(s["doc_id"])
        if m is None:
            outcome = "missing"
        else:
            try:
                from agentsearch.connectors.runner import verify
                from agentsearch.connectors.service import runtime_config
                # OAuth connectors cannot act as another user: verify answers `unsupported` without a token.
                cfg = await runtime_config(tid, {**m, "id": m["connector_id"]}, m["config"] or {}, need_token=False)
                v = await _maybe(verify(m["kind"], cfg, m["source_id"], email))
                outcome = v.get("outcome", "unsupported")
            except Exception as e:
                activity.logger.warning("verify failed for %s: %s", s["doc_id"], e)
                outcome = "error"
        results.append({"sid": s["sid"], "doc_id": s["doc_id"], "outcome": outcome})
        if outcome in ("denied", "missing"):
            dropped.append(s["sid"])
        if outcome == "denied" and m is not None:
            resync.add(str(m["connector_id"]))
    async with db.tenant_conn(tid) as conn, conn.cursor() as cur:
        await cur.executemany(
            "INSERT INTO verification (tenant_id, run_id, doc_id, outcome) VALUES (%s, %s, %s, %s)",
            [(tid, ctx["run_id"], r["doc_id"], r["outcome"] if r["outcome"] in
              ("ok", "denied", "missing", "changed", "unsupported") else "error") for r in results])
    for cid in resync:
        await _trigger_resync(tid, cid)
    await runlog.append(ctx["run_id"], "progress", {"verification": results, "dropped": dropped,
                                                    "duration_ms": round((time.perf_counter() - t0) * 1000, 1)})
    return {"dropped": dropped, "results": results, "resynced": sorted(resync)}


async def _trigger_resync(tenant_id: str, connector_id: str) -> None:
    try:
        from agentsearch.workflows.connector_sync import start_sync
        await start_sync(tenant_id, connector_id)
    except Exception as e:
        activity.logger.info("resync of %s not started: %s", connector_id, e)


# ---------------------------------------------------------------- escalation helpers


@activity.defn(name="agent_calibrated")
async def calibrated(tier: str) -> bool:
    """True if evals/calibration.json marks `tier` calibrated (ece < 0.1 and n >= 30)."""
    from agentsearch.config import REPO_ROOT

    path = REPO_ROOT / "evals" / "calibration.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    entry = (data.get("tiers") if isinstance(data.get("tiers"), dict) else data).get(tier)
    if isinstance(entry, bool):
        return entry
    if isinstance(entry, dict):
        if "calibrated" in entry:
            return bool(entry["calibrated"])
        try:
            return float(entry["ece"]) < 0.1 and int(entry["n"]) >= 30
        except (KeyError, TypeError, ValueError):
            return False
    return False


@activity.defn(name="agent_create_child_run")
async def create_child_run(p: dict[str, Any]) -> str:
    from agentsearch import db

    async with db.tenant_conn(p["tenant_id"]) as conn:
        await conn.execute(
            """INSERT INTO run (id, tenant_id, user_id, kind, parent_run_id, tier, status, input, workflow_id)
               VALUES (%s, %s, %s, 'research', %s, %s, 'queued', %s, %s) ON CONFLICT (id) DO NOTHING""",
            (p["run_id"], p["tenant_id"], p["user_id"], p["parent_run_id"], p["tier"], json.dumps(p["input"]),
             f"run:{p['parent_run_id']}"))  # it runs inside its parent's task
    return p["run_id"]


# ---------------------------------------------------------------- finalize


async def _partial_text(tenant_id: str, run_id: str, step: int) -> str:
    from agentsearch import runlog
    evs = await runlog.read(UUID(tenant_id), run_id, 0)
    return "".join(e.data.get("text", "") for e in evs
                   if e.type == "delta" and e.data.get("step") == step and e.data.get("channel", "answer") == "answer")


def limit_reached(sources: list[dict[str, Any]], max_sources: int | None, ended_at_limit: bool) -> bool:
    """A chat run stopped short: it ran out of steps or time, or read as many sources as its tier allows. The web
    then offers "Continue with more sources" at the next tier."""
    if ended_at_limit:
        return True
    read = sum(1 for s in sources if not s.get("listed"))
    return bool(max_sources) and read >= int(max_sources)


def chat_output(answer: str, status: str, path: str | None, sources: list[dict[str, Any]],
                max_sources: int | None, ended_at_limit: bool) -> dict[str, Any]:
    """A chat run's stored output. A quick answer read only the instant sources by design, so it is never marked
    limit_reached (the web offers "Research deeper" for it instead)."""
    out: dict[str, Any] = {"answer": answer}
    if path:
        out["path"] = path
    if status == "completed" and path != "quick" and limit_reached(sources, max_sources, ended_at_limit):
        out["limit_reached"] = True
    return out


def _count_check(answer: str, sources: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The answer verifier's count gate (facts/consistency.py): counts and totals the answer states for
    query_documents results must match the records it cites. None when the run made no such query."""
    from agentsearch.facts.consistency import check_answer, collect
    ledgers = collect(sources)
    if not ledgers:
        return None
    issues = check_answer(answer, ledgers)
    return {"ok": not issues and all(lg["ok"] for lg in ledgers), "queries": len(ledgers),
            "tool_gate_failed": [lg["qid"] for lg in ledgers if not lg["ok"]], "issues": issues}


@activity.defn(name="agent_finalize")
async def finalize(p: dict[str, Any]) -> dict[str, Any]:
    """Write the run's result, record cited rows, settle the budget, clear the chat session, emit the last
    event (`final` or `error`) and flush the run log. Idempotent (safe to retry).

    p: ctx, status, error?, sources, reservation_id?, cost_usd, index_generation?, llm_calls?,
       chat: answer? | partial_step? | limit?    research: output?, basis?"""
    from agentsearch import tracing

    with tracing.span("agent.finalize", **{"agentsearch.run_id": p["ctx"]["run_id"],
                                           "agentsearch.status": p["status"]}):
        return await _finalize(p)


async def _finalize(p: dict[str, Any]) -> dict[str, Any]:
    from agentsearch import db, runlog
    from agentsearch.agent.basis import (
        chat_basis,
        cited_rows,
        is_unsupported,
        split_confidence,
        split_support,
        strip_markers,
    )
    from agentsearch.agent.tools import DEPS

    t0 = time.perf_counter()
    ctx, status = p["ctx"], p["status"]
    tid, run_id = ctx["tenant_id"], ctx["run_id"]
    sources = p.get("sources") or []
    output, basis = p.get("output"), p.get("basis")
    if ctx["kind"] == "chat":
        answer = p.get("answer")
        if not answer and p.get("partial_step"):
            answer = await _partial_text(tid, run_id, p["partial_step"])
        if answer or status in ("completed", "cancelled"):
            answer, conf = split_confidence(answer or "")
            answer, support = split_support(answer)
            if conf is None:  # the model may put the lines in either order
                answer, conf = split_confidence(answer)
            if is_unsupported(answer, conf, support):
                answer = strip_markers(answer)  # nothing supports the answer: no citations at all
            count_check = _count_check(answer, sources)
            if count_check and count_check["issues"]:
                from agentsearch.facts.consistency import note
                answer += note(count_check["issues"])
            output = chat_output(answer, status, p.get("path"), sources, ctx.get("max_sources"),
                                 bool(p.get("limit")))
            if count_check:
                output["count_check"] = count_check
            basis = chat_basis(answer, sources, conf)
    cost = float(p.get("cost_usd") or 0.0)
    if p.get("reservation_id"):
        from agentsearch.llm import client as llm
        try:
            settled = await llm.settle(p["reservation_id"], "success" if status == "completed" else "failure")
            if status == "completed" and settled.get("spent_usd") is not None:
                cost = float(settled["spent_usd"])
        except Exception as e:
            raise ApplicationError(f"settle failed: {e}") from e  # retried (agent_base._finalize)
    cost += float(p.get("children_cost_usd") or 0.0)
    async with db.tenant_conn(tid) as conn:
        await conn.execute(
            """UPDATE run SET status = %s, output = %s, basis = %s, cost_usd = %s, error = %s,
                      index_generation = COALESCE(%s, index_generation), finished_at = COALESCE(finished_at, now())
               WHERE id = %s""",
            (status, json.dumps(output) if output is not None else None,
             json.dumps(basis) if basis is not None else None, cost, p.get("error"), p.get("index_generation"),
             run_id))
        if ctx.get("session_id"):
            await conn.execute("UPDATE chat_session SET active_run_id = NULL, updated_at = now() "
                               "WHERE id = %s AND active_run_id = %s", (ctx["session_id"], run_id))
    await DEPS.record(tid, run_id, cited_rows(basis or {}), "cited")
    if status == "completed":
        from agentsearch import audit
        await audit.log_run_completion(tid, run_id)
    timing = {"llm_calls": list(p.get("llm_calls") or []),
              "finalize_ms": round((time.perf_counter() - t0) * 1000, 1)}
    type_, data = runlog.terminal_event(status, output, basis, cost, p.get("error"), timing)
    if not await runlog.append_terminal(tid, run_id, type_, data):
        await runlog.flush_to_pg(UUID(tid), run_id)
    return {"status": status, "output": output, "basis": basis, "cost_usd": cost, "error": p.get("error")}


@activity.defn(name="agent_post_webhook")
async def post_webhook(p: dict[str, Any]) -> int:
    import httpx
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(p["url"], json={"run_id": p["run_id"], "status": p["status"]})
    if r.status_code >= 500:
        raise ApplicationError(f"webhook returned {r.status_code}")  # retried
    return r.status_code

