"""Agent runs on the task substrate: task kinds `run.chat` and `run.research`, the enqueue helpers the API calls in
the transaction that creates the run row, and the hooks that finalize a run its worker could not.

- One task per run, idempotency key `run:<run_id>`; a chat turn also holds the singleton key `chat:<session_id>`
  (one active turn per session, as Temporal's workflow-id uniqueness did).
- deadline_at = created + total_wall_s(tier, escalate_to): the old execution timeout. The run stops at its hard
  deadline (deadline - finalize reserve) and finalizes as timed_out itself; if it cannot (its worker died, or
  finalize hung) the substrate runs `_on_deadline`, which finalizes it as timed_out from its checkpoint (partial
  answer, sources, reservation). A run is never left `running`.
- A worker that dies mid-run loses its lease; the run is claimed again and resumes from its checkpoint (the last
  completed tool step). After RUN_MAX_ATTEMPTS lost attempts it is closed as `abandoned`.
"""
import logging
from typing import Any
from uuid import UUID

from agentsearch import db
from agentsearch.tasks import activity, queue
from agentsearch.tasks.worker import Kind, Outcome
from agentsearch.workflows import activities as _acts  # noqa: F401 - registers the agent activities
from agentsearch.workflows.agent_base import AgentBase, total_wall_s
from agentsearch.workflows.chat import ChatTurnWorkflow
from agentsearch.workflows.chat import workflow_id_for as chat_key
from agentsearch.workflows.research import ResearchWorkflow

log = logging.getLogger("agentsearch.runs")
RUN_MAX_ATTEMPTS = 3
RUN_PRIORITY = 10  # interactive work first within the agent queue
TERMINAL = ("completed", "failed", "cancelled")


def run_key(run_id: Any) -> str:
    return f"run:{run_id}"


async def enqueue_chat(conn, tenant_id: Any, inp: dict[str, Any]) -> dict[str, Any]:
    """In the API's tenant transaction. Raises queue.AlreadyActive if the session has a live turn."""
    return await queue.enqueue(conn, "run.chat", inp, tenant_id=tenant_id, idempotency_key=run_key(inp["run_id"]),
                               singleton_key=chat_key(inp["session_id"]), deadline_s=total_wall_s(inp["tier"]),
                               max_attempts=RUN_MAX_ATTEMPTS, priority=RUN_PRIORITY)


async def enqueue_research(conn, tenant_id: Any, inp: dict[str, Any]) -> dict[str, Any]:
    return await queue.enqueue(conn, "run.research", inp, tenant_id=tenant_id,
                               idempotency_key=run_key(inp["run_id"]),
                               deadline_s=total_wall_s(inp["tier"], inp.get("escalate_to")),
                               max_attempts=RUN_MAX_ATTEMPTS, priority=RUN_PRIORITY)


async def cancel(conn, run_id: Any) -> bool:
    """Request a stop of the run's task (in the caller's tenant transaction). -> False if it is not live."""
    return await queue.request_cancel(conn, idempotency_key=run_key(run_id)) is not None


async def is_live(conn, run_id: Any) -> bool:
    """Does the run have a queued or running task? (Visible under the caller's RLS.)"""
    t = await queue.by_key(conn, run_key(run_id))
    return t is not None and t["state"] in queue.LIVE


async def _run_status(tenant_id: str, run_id: str) -> str | None:
    async with db.tenant_conn(tenant_id) as conn:
        r = await (await conn.execute("SELECT status FROM run WHERE id = %s", (run_id,))).fetchone()
    return r["status"] if r else None


def _outcome(status: str, error: str | None, result: Any) -> Outcome:
    if status == "failed":
        return Outcome("timed_out" if error == "timed_out" else "failed", result, error)
    return Outcome(status if status in ("completed", "cancelled") else "completed", result, error)


async def _execute(task, cls: type[AgentBase]) -> Outcome:
    inp = task.payload
    status = await _run_status(inp["tenant_id"], inp["run_id"])
    if status is None:
        return Outcome("cancelled", error="run deleted")
    if status in TERMINAL:  # already finalized (by an earlier attempt, or closed by the reaper)
        return _outcome(status, None, {"status": status})
    wf = cls(task)
    task.on_cancel(lambda: wf._request_stop(inp["run_id"]))
    r = await wf.run(inp)
    out = {"status": r.get("status"), "cost_usd": r.get("cost_usd")}
    return _outcome(r.get("status") or "completed", r.get("error"), out)


async def run_chat(task) -> Outcome:
    return await _execute(task, ChatTurnWorkflow)


async def run_research(task) -> Outcome:
    return await _execute(task, ResearchWorkflow)


async def _last_answer_step(tenant_id: str, run_id: str) -> int | None:
    from agentsearch import runlog
    evs = await runlog.read(UUID(tenant_id), run_id, 0)
    steps = [e.data.get("step") for e in evs
             if e.type == "delta" and e.data.get("channel", "answer") == "answer" and e.data.get("step")]
    return max(steps) if steps else None


async def _on_deadline(task) -> None:
    """The run is past its deadline and its own timer could not finalize it: finalize it as timed_out from its
    checkpoint, keeping the partial answer, and release its budget."""
    from agentsearch.workflows.run_reaper import release_reservations

    inp = task.payload
    tid, run_id = inp["tenant_id"], inp["run_id"]
    if await _run_status(tid, run_id) not in ("queued", "running"):
        return
    kind = "chat" if task.kind == "run.chat" else "research"
    cp = task.checkpoint or {}
    snap = (cp.get("finalize") or {}) if cp.get("phase") == "finalize" else {}
    ctx = AgentBase()._ctx(inp, kind)
    p = {"ctx": ctx, "status": "failed", "error": "timed_out",
         "sources": cp.get("sources") or inp.get("sources") or [], "reservation_id": cp.get("reservation_id"),
         "cost_usd": float(cp.get("cost") or 0.0), "index_generation": cp.get("index_generation"),
         "llm_calls": cp.get("llm_calls") or []}
    if kind == "chat":
        p["answer"] = snap.get("answer") or cp.get("last_text") or None
        p["partial_step"] = await _last_answer_step(tid, run_id)
        if inp.get("path"):
            p["path"] = inp["path"]
    log.warning("run %s (task %s) past its deadline: finalizing as timed_out", run_id, task.id)
    await activity.call("agent_finalize", p, attempts=3, timeout_s=60, task_id=task.id)
    await release_reservations(tid, run_id)  # one reserved before the first checkpoint
    if kind == "research" and inp.get("webhook_url"):
        try:
            await activity.call("agent_post_webhook", {"url": inp["webhook_url"], "run_id": run_id,
                                                       "status": "failed"}, attempts=3, timeout_s=30)
        except Exception:
            log.warning("webhook delivery failed for run %s", run_id)


async def _on_failure(task, reason: str) -> None:
    """The run's workers kept dying (or the handler kept failing): close it as abandoned."""
    from agentsearch.workflows.run_reaper import close_run

    inp = task.payload
    await close_run(inp["tenant_id"], inp["run_id"], "abandoned")


TASKS = [
    Kind("run.chat", run_chat, queue="agent", on_deadline=_on_deadline, on_failure=_on_failure),
    Kind("run.research", run_research, queue="agent", on_deadline=_on_deadline, on_failure=_on_failure),
]
