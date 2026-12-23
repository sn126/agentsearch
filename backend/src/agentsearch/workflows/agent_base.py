"""Machinery shared by ChatTurnWorkflow and ResearchWorkflow: one agent run, executed in-process by a task
(tasks/worker.py) on the Postgres task substrate.

Activities (start, LLM step, tool call, finalize, ...) are called by name through tasks.activity with a retry
policy; tests pass their own implementations in `acts`. Message history and sources are plain JSON. Before each
LLM call of the tool loop the run's state is checkpointed on its task, so a run whose worker died resumes from
its last completed tool step on another worker.
"""
import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from agentsearch import runerrors
from agentsearch.agent.tools import tool_defs
from agentsearch.llm.tiers import ORDER, TIERS
from agentsearch.tasks import activity
from agentsearch.tasks.activity import ActivityError, ApplicationError

AGENT_QUEUE = "agent"
SOFT_DEADLINE_FRACTION = 0.7  # stop gathering here; the rest of wall_s is for the final answer and finalize
# Hard deadline = the task's deadline (created + total wall time) minus this reserve (clamped), so finalize
# always runs before the substrate's own deadline enforcement (a run must be finalized, never left `running`
# with its budget held).
FINALIZE_RESERVE_FRACTION = 0.1
FINALIZE_RESERVE_MIN_S = 10.0
FINALIZE_RESERVE_MAX_S = 20.0
# The worker's deadline watchdog (tasks/worker.py) fires this far past the task's deadline, so the run's own
# hard-deadline timer here always fires first and finalizes the run as timed_out with its partial answer; the
# watchdog only acts when the run could not (two timers racing at the same instant).
DEADLINE_MARGIN_S = 2.0
CANCEL_WAIT_S = 3.0  # after the deadline or a stop, wait at most this long for the cancelled activity
CHECKPOINT_VERSION = 1
# Cost steering: gather another step only if the spend so far, that step (estimated as the last gather step: the
# cached prefix keeps the next one close to it) and the final answer fit in the run's cost cap. The final answer is
# reserved as the gateway prices it before admitting it (llm/pricing.affordable_max_tokens): its whole prompt at the
# uncached input rate, plus FINAL_OUTPUT_TOKENS of output; the prompt is counted with its source excerpts trimmed
# (TRIM_EXCERPT_CHARS), as the final call trims them when the full prompt would not fit. Without prices (fake or
# unpriced models) the final answer is reserved as one more step. Otherwise stop and answer from what was found; a
# step the gateway still refuses for the cost limit also ends gathering (see _gather).
STEPS_RESERVED = 2
TOKENS_PER_CHAR = 0.25 * 1.25  # the gateway's 4 bytes per token, with a margin: JSON and numbers run denser
TRIM_EXCERPT_CHARS = 300


class Stopped(Exception):
    """The run was stopped (cancel requested)."""


class DeadlineExceeded(Exception):
    """The hard deadline passed: stop all work and finalize the run as failed (`timed_out`)."""


def total_wall_s(tier: str, escalate_to: str | None = None) -> int:
    """The run's deadline: the tier's wall_s, plus the wall_s of every tier a run may escalate into."""
    total = TIERS[tier].wall_s
    if escalate_to and escalate_to in ORDER and ORDER.index(escalate_to) > ORDER.index(tier):
        total += sum(TIERS[t].wall_s for t in ORDER[ORDER.index(tier) + 1: ORDER.index(escalate_to) + 1])
    return total


def finalize_reserve_s(total_s: float) -> float:
    return min(FINALIZE_RESERVE_MAX_S, max(FINALIZE_RESERVE_MIN_S, total_s * FINALIZE_RESERVE_FRACTION))


# activity name -> error code when it fails with an error that has no known code (retries exhausted, timeout)
_ACTIVITY_CODES = {"agent_tool_call": "tool_failed", "agent_llm_step": "llm_failed"}


def error_code(e: BaseException) -> str:
    """A documented run error code (runerrors.MESSAGES) for a failure, never a raw exception class name."""
    cur: BaseException | None = e
    while cur is not None:
        if isinstance(cur, ApplicationError) and cur.type and runerrors.known(cur.type):
            return cur.type
        cur = cur.__cause__
    if isinstance(e, ActivityError):
        return _ACTIVITY_CODES.get(e.activity_type, "internal_error")
    return "internal_error"


class AgentBase:
    def __init__(self, task: Any = None, *, acts: dict[str, Any] | None = None,
                 deadline_s: float | None = None) -> None:
        """task: the TaskContext running this run (deadline, checkpoint, clock); None in unit tests, where
        `deadline_s` plays the old execution timeout and `acts` replaces activities by name."""
        self._task = task
        self._acts = acts or {}
        self._deadline_s = deadline_s
        self._t0 = task.now() if task is not None else datetime.now(UTC)
        self._state = "queued"
        self._step = 0
        self._cost = 0.0
        self._stop = False
        self._run_id: str | None = None  # this execution's run id; a stop for another run is ignored
        self._stop_for: str | None = None
        self._current: asyncio.Task | None = None
        self._children: list[AgentBase] = []
        self._sources: list[dict[str, Any]] = []
        self._counters: dict[str, int] = {"sources_considered": 0, "sources_read": 0}
        self._reservation_id: str | None = None
        self._index_generation: str | None = None
        self._last_text = ""
        self._notes: list[str] = []
        self._last_step_cost = 0.0  # cost of the last gather step, for the cost steering in _gather
        self._final_prices: dict[str, list[float]] = {}  # stage -> USD per token [input, output] (agent/loop.py)
        self._llm_calls: list[dict[str, Any]] = []  # per-call timing from agent_llm_step, for the run's timing
        self._deadline: datetime | None = None  # soft: stop gathering, ask for a final answer
        self._hard_deadline: datetime | None = None  # hard: stop everything, finalize as timed_out

    # -------------------------------------------------------- stop / status

    def _status(self) -> dict[str, Any]:
        return {"state": self._state, "step": self._step, "cost_usd": round(self._cost, 6)}

    def _request_stop(self, run_id: str | None = None) -> None:
        # a stop names its run so it can never cancel a newer turn that started after the caller looked
        if run_id and self._run_id and run_id != self._run_id:
            return
        if run_id and self._run_id is None:
            self._stop_for = run_id
        self._stop = True
        if self._current is not None:
            self._current.cancel()
        for c in self._children:  # escalation children finalize as cancelled
            c._request_stop()

    # -------------------------------------------------------- helpers

    def _ctx(self, inp: dict[str, Any], kind: str) -> dict[str, Any]:
        self._run_id = inp["run_id"]
        if self._stop_for and self._stop_for != self._run_id:  # stop arrived before run start, for another run
            self._stop, self._stop_for = False, None
        tier = TIERS[inp["tier"]]
        return {"run_id": inp["run_id"], "tenant_id": inp["tenant_id"], "user_id": inp["user_id"], "kind": kind,
                "tier": tier.name, "session_id": inp.get("session_id"), "max_sources": tier.max_sources,
                "search_mode": tier.search_mode, "connector_ids": inp.get("connector_ids")}

    def _now(self) -> datetime:
        return self._task.now() if self._task is not None else datetime.now(UTC)

    def _remaining_s(self) -> float:
        if self._deadline is None:
            return 600.0
        return (self._deadline - self._now()).total_seconds()

    def _hard_remaining_s(self) -> float | None:
        if self._hard_deadline is None:
            return None
        return (self._hard_deadline - self._now()).total_seconds()

    def _set_deadlines(self, wall_s: int) -> None:
        now = self._now()
        started, total = self._t0, self._deadline_s
        if self._task is not None and self._task.deadline_at is not None:
            started = self._task.created_at
            total = (self._task.deadline_at - started).total_seconds()
        if total:
            self._hard_deadline = started + timedelta(seconds=max(1.0, total - finalize_reserve_s(total)))
        soft = now + timedelta(seconds=wall_s * SOFT_DEADLINE_FRACTION)
        self._deadline = min(soft, self._hard_deadline) if self._hard_deadline else soft

    async def _act(self, name: str, arg: Any, *, timeout_s: float = 60, retries: int = 3,
                   cancellable: bool = True, **_: Any) -> Any:
        if cancellable and self._stop:
            raise Stopped()
        # Cancellable (agent-loop) work is bounded by the hard deadline across all retry attempts.
        hard = self._hard_remaining_s() if cancellable else None
        if hard is not None and hard <= 0:
            raise DeadlineExceeded()
        task = self._task
        h = asyncio.create_task(activity.call(
            name, arg, attempts=retries, timeout_s=timeout_s, fn=self._acts.get(name),
            task_id=task.id if task is not None else None, workflow_id=task.key if task is not None else None))
        if cancellable:
            self._current = h
        try:
            try:
                done, _ = await asyncio.wait({h}, timeout=hard)
            except asyncio.CancelledError:  # the run itself is being stopped by the worker (shutdown, lost lease)
                h.cancel()
                await asyncio.wait({h}, timeout=CANCEL_WAIT_S)
                raise
            if not done:  # the hard deadline: cancel the activity, never wait long for it
                h.cancel()
                await asyncio.wait({h}, timeout=CANCEL_WAIT_S)
                raise DeadlineExceeded()
            if h.cancelled():
                raise Stopped()  # only a stop cancels an activity
            exc = h.exception()
            if exc is not None:
                if cancellable and self._stop:
                    raise Stopped() from exc
                if hard is not None and (self._hard_remaining_s() or 0) <= 1:
                    raise DeadlineExceeded() from exc
                raise exc
            result = h.result()
        finally:
            if cancellable:
                self._current = None
        if cancellable and self._stop:  # finished before the stop reached it: still a stopped run
            raise Stopped()
        return result

    async def _llm(self, ctx: dict[str, Any], **p: Any) -> dict[str, Any]:
        self._step += 1
        timeout = max(30.0, min(600.0, self._remaining_s() + 60))
        r = await self._act("agent_llm_step", {"run_id": ctx["run_id"], "reservation_id": self._reservation_id,
                                               "tier": ctx["tier"], "tenant_id": ctx["tenant_id"],
                                               "step": self._step, **p},
                            timeout_s=timeout, retries=3)
        self._cost += float(r.get("cost_usd") or 0.0)
        if isinstance(r.get("timing"), dict):
            self._llm_calls.append(r["timing"])
        return r

    async def _gather(self, ctx: dict[str, Any], messages: list[dict[str, Any]], system: str,
                      channel: str = "answer") -> str:
        """The tool loop. Mutates `messages`. -> end reason: end_turn | max_steps | deadline | max_tokens |
        refusal | budget (near the run's cost cap: answer from what was found)."""
        tier = TIERS[ctx["tier"]]
        tools = tool_defs(eager_input_streaming=True)
        while True:
            if self._step >= tier.max_steps:
                return "max_steps"
            if self._remaining_s() <= 0:
                return "deadline"
            if self._budget_low(tier):
                return "budget"
            await self._checkpoint("gather", messages=messages)
            self._state = "thinking"
            before = self._cost
            try:
                r = await self._llm(ctx, system=system, messages=messages, tools=tools, channel=channel)
            except ActivityError as e:
                # the gateway refused this step for the run's cost limit, judged on the step's whole prompt; the
                # final answer's prompt is smaller and may still fit: let the caller try it when there is evidence
                if error_code(e) == "run_limit_reached" and self._sources:
                    return "budget"
                raise
            self._last_step_cost = self._cost - before
            self._final_prices = r.get("final_prices") or self._final_prices
            content, stop = r["content"], r["stop_reason"]
            if content:
                messages.append({"role": "assistant", "content": content})
            if r.get("text"):
                self._last_text = r["text"]
                self._notes.append(r["text"])
            if stop == "pause_turn":
                continue
            if stop == "refusal":
                return "refusal"
            tool_uses = [b for b in content if b.get("type") == "tool_use"]
            if not tool_uses:
                return "end_turn"
            if stop == "max_tokens":  # a truncated tool input parses as a valid partial object: never run it
                messages.pop()
                return "max_tokens"
            self._state = "searching"
            results = []
            for tu in tool_uses:
                tr = await self._act("agent_tool_call", {"ctx": ctx, "tool_use": tu, "sources": self._sources,
                                                         "counters": self._counters, "step": self._step},
                                     timeout_s=120, retries=3)
                self._sources = tr["sources"]
                self._counters = tr["counters"]
                self._index_generation = tr.get("index_generation") or self._index_generation
                results.append(tr["tool_result"])
            messages.append({"role": "user", "content": results})  # all tool_results in one user message

    # the final call, for the cost steering: subclasses say which stage answers and how long its prompt is
    FINAL_STAGE = "answer"
    FINAL_OUTPUT_TOKENS = 1500

    def _final_prompt_chars(self, trim: bool) -> int:
        """Length of the final call's request (system, messages, schema) if it were made now. 0 = unknown."""
        return 0

    def _final_estimate(self, trim: bool) -> float | None:
        """USD the gateway will require for the final call (uncached prompt + FINAL_OUTPUT_TOKENS), or None."""
        pr = self._final_prices.get(self.FINAL_STAGE)
        chars = self._final_prompt_chars(trim)
        if not pr or not chars:
            return None
        return (chars * TOKENS_PER_CHAR + 1) * pr[0] + self.FINAL_OUTPUT_TOKENS * pr[1]

    def _trim_final(self, ctx: dict[str, Any]) -> bool:
        """Trim the final prompt's excerpts when the full prompt would not fit in what is left of the cost cap."""
        cap = TIERS[ctx["tier"]].max_cost_usd
        est = self._final_estimate(trim=False)
        return bool(cap and est is not None and self._cost + est > cap)

    def _budget_low(self, tier: Any) -> bool:
        """True when another gather step plus the final answer would not fit in the run's cost cap."""
        if not self._last_step_cost or not tier.max_cost_usd:
            return False
        final = self._final_estimate(trim=True)
        if final is None:
            final = self._last_step_cost * (STEPS_RESERVED - 1)
        return self._cost + self._last_step_cost + final > tier.max_cost_usd + 1e-9

    async def _start(self, ctx: dict[str, Any], wall_s: int) -> dict[str, Any]:
        self._set_deadlines(wall_s)
        self._state = "starting"
        r = await self._act("agent_start_run", ctx, timeout_s=60, retries=5, cancellable=False)
        if r.get("ok"):
            self._reservation_id = r["reservation_id"]
        return r

    async def _finalize(self, ctx: dict[str, Any], status: str, **p: Any) -> dict[str, Any]:
        self._state = "finalizing"
        payload = {"ctx": ctx, "status": status, "sources": self._sources, "reservation_id": self._reservation_id,
                   "cost_usd": self._cost, "index_generation": self._index_generation, "llm_calls": self._llm_calls,
                   **p}
        await self._checkpoint("finalize", finalize=payload)
        r = await self._act("agent_finalize", payload, timeout_s=60, retries=10, cancellable=False)
        self._state = status
        return r

    # -------------------------------------------------------- checkpoint / resume

    def _snapshot(self) -> dict[str, Any]:
        return {"v": CHECKPOINT_VERSION, "step": self._step, "cost": self._cost, "sources": self._sources,
                "counters": self._counters, "reservation_id": self._reservation_id,
                "index_generation": self._index_generation, "last_text": self._last_text, "notes": self._notes,
                "llm_calls": self._llm_calls,
                "deadline": self._deadline.isoformat() if self._deadline else None,
                "hard_deadline": self._hard_deadline.isoformat() if self._hard_deadline else None}

    async def _checkpoint(self, phase: str, **extra: Any) -> None:
        """Save the run's state on its task (top-level runs only; escalation children restart with the parent)."""
        if self._task is None or getattr(self, "_child", False):
            return
        await self._task.save({"phase": phase, **self._snapshot(), **extra})

    def _resume_point(self) -> dict[str, Any] | None:
        """The checkpoint of an earlier attempt of this run (its worker died), or None for a fresh start."""
        t = self._task
        if t is None or getattr(self, "_child", False) or t.attempt <= 1 or not t.checkpoint:
            return None
        cp = t.checkpoint
        return cp if cp.get("v") == CHECKPOINT_VERSION else None

    def _restore(self, cp: dict[str, Any]) -> None:
        # The interrupted attempt may have streamed part of step N+1: continue at N+2, so the resumed call's deltas
        # never mix with the dead one's under one step number.
        self._step = int(cp.get("step") or 0) + 1
        self._cost = float(cp.get("cost") or 0.0)
        self._sources = cp.get("sources") or []
        self._counters = cp.get("counters") or self._counters
        self._reservation_id = cp.get("reservation_id")
        self._index_generation = cp.get("index_generation")
        self._last_text = cp.get("last_text") or ""
        self._notes = cp.get("notes") or []
        self._llm_calls = cp.get("llm_calls") or []
        self._deadline = datetime.fromisoformat(cp["deadline"]) if cp.get("deadline") else None
        self._hard_deadline = datetime.fromisoformat(cp["hard_deadline"]) if cp.get("hard_deadline") else None


__all__ = [
    "AGENT_QUEUE",
    "ActivityError",
    "AgentBase",
    "DeadlineExceeded",
    "Stopped",
    "error_code",
    "total_wall_s",
]
