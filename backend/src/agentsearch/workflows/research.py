"""ResearchWorkflow: gather with tools, verify (core+), structured final call with per-field basis,
escalate low-confidence fields to the next calibrated tier, webhook on completion. Runs as task `run.research`
keyed `run:<run_id>`; escalation children run in-process as their own runs (rows) under the parent's task."""
import asyncio
import json
import logging
import uuid
from typing import Any

from agentsearch.agent import answer_check, prompts
from agentsearch.agent import basis as B
from agentsearch.llm.tiers import ORDER, TIERS, next_tier
from agentsearch.workflows.agent_base import (
    TRIM_EXCERPT_CHARS,
    ActivityError,
    AgentBase,
    DeadlineExceeded,
    Stopped,
    error_code,
    total_wall_s,
)

log = logging.getLogger("agentsearch.research")
VERIFY_TOP_N = 5
MAX_ESCALATED_FIELDS = 5
MIN_CHILD_S = 30  # do not start an escalation child with less time than this
CHILD_STOP_WAIT_S = 8.0  # stopped children finalize within the parent's finalize reserve


def workflow_id_for(run_id: str) -> str:
    """Stored as run.workflow_id: the task key of the run (children carry their root run's key)."""
    return f"run:{run_id}"


def verify_candidates(sources: list[dict[str, Any]], notes: list[str], n: int = VERIFY_TOP_N) -> list[dict]:
    """Docs cited in the gathering notes first, then the earliest-retrieved sources, up to n."""
    by_sid = {s["sid"]: s for s in sources}
    picked: list[dict[str, Any]] = []
    for sid in B.parse_markers("\n".join(notes)):
        if sid in by_sid and by_sid[sid] not in picked:
            picked.append(by_sid[sid])
    for s in sources:
        if s not in picked:
            picked.append(s)
    return picked[:n]


def low_fields(basis: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    out = [f for f, fb in basis.items() if fb.get("confidence") == "low" and B.sub_schema(schema, f) is not None]
    return out[:MAX_ESCALATED_FIELDS]


class ResearchWorkflow(AgentBase):
    """Input: {run_id, tenant_id, user_id, tier, input, output_schema, webhook_url?, escalate_to?,
    connector_ids?, field?}."""

    FINAL_STAGE = "extract"
    FINAL_OUTPUT_TOKENS = 2000  # a structured result with its basis
    _research_task: Any = None
    _schema: dict[str, Any] | None = None

    def stop(self, run_id: str | None = None) -> None:
        self._request_stop(run_id)

    def status(self) -> dict[str, Any]:
        return self._status()

    async def run(self, inp: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(inp, "research")
        schema = inp["output_schema"]
        self._research_task, self._schema = inp["input"], schema
        cp = self._resume_point()
        if cp is not None and cp.get("phase") == "finalize":  # died while finalizing: finish that (idempotent)
            self._restore(cp)
            p = {k: v for k, v in cp["finalize"].items() if k not in ("ctx", "sources", "reservation_id",
                                                                      "cost_usd", "index_generation", "llm_calls")}
            return await self._done(inp, await self._finalize(ctx, **p))
        if cp is not None:
            self._restore(cp)
            messages = cp["messages"]
        else:
            start = await self._start(ctx, TIERS[ctx["tier"]].wall_s)
            if not start.get("ok"):
                result = await self._finalize(ctx, "failed", error=start.get("error", "start_failed"))
                return await self._done(inp, result)
            messages = [{"role": "user", "content": prompts.research_task(inp["input"], schema, inp.get("field"))
                         + prompts.budget_hint(ctx["tier"])}]
        status, error, output, basis, children_cost = "completed", None, None, None, 0.0
        try:
            end = await self._gather(ctx, messages, prompts.RESEARCH_SYSTEM, channel="notes")
            if end == "refusal":
                status, error = "failed", "refusal"
            else:
                if ORDER.index(ctx["tier"]) >= ORDER.index("core") and self._sources:
                    self._state = "verifying"
                    v = await self._act("agent_verify_sources", {
                        "ctx": ctx, "sources": verify_candidates(self._sources, self._notes)},
                        timeout_s=300, retries=2)
                    dropped = set(v.get("dropped") or [])
                    self._sources = [{**s, "dropped": True} if s["sid"] in dropped else s for s in self._sources]
                output, basis, error = await self._final_call(ctx, inp, schema)
                if error:
                    status = "failed"
                else:
                    children_cost = await self._escalate(ctx, inp, schema, output, basis)
        except Stopped:
            status = "cancelled"
        except DeadlineExceeded:
            status, error = "failed", "timed_out"
        except ActivityError as e:
            status, error = "failed", error_code(e)
        result = await self._finalize(ctx, status, error=error, output=output, basis=basis,
                                      children_cost_usd=children_cost)
        return await self._done(inp, result)

    async def _final_call(self, ctx, inp, schema) -> tuple[Any, dict | None, str | None]:
        self._state = "answering"
        active = [s for s in self._sources if not s.get("dropped")]
        wrapper = B.wrapper_schema(schema)
        content = self._final_content(self._trim_final(ctx))
        parsed, error = await self._final_once(ctx, wrapper, content)
        if parsed is not None:
            # one retry of the answer step when it came back empty / all-zero, or with a count of 0 beside its
            # items, although the research cites sources (agent/answer_check.py); keep the first if it is no better
            reason = answer_check.research_retry_reason(parsed["output"], self._notes, active)
            if reason:
                try:
                    again, _ = await self._final_once(ctx, wrapper, content + prompts.final_retry_note(reason))
                except ActivityError:  # e.g. the cost limit: keep the first answer
                    again = None
                if again is not None and answer_check.research_retry_reason(again["output"], self._notes,
                                                                            active) is None:
                    parsed = again
        if parsed is None:
            return None, None, error
        return parsed["output"], B.research_basis(parsed["basis"], self._sources), None

    def _final_content(self, trim: bool) -> str:
        active = [s for s in self._sources if not s.get("dropped")]
        # notes written while a now-dropped source was visible may repeat its text: leave them out then
        notes = "" if len(active) < len(self._sources) else "\n\n".join(self._notes)
        return prompts.final_research_message(self._research_task, self._schema or {}, active, notes,
                                              TRIM_EXCERPT_CHARS if trim else None)

    def _final_prompt_chars(self, trim: bool) -> int:
        if self._schema is None:
            return 0
        return (len(prompts.RESEARCH_SYSTEM) + len(self._final_content(trim))
                + len(json.dumps(B.wrapper_schema(self._schema))))

    async def _final_once(self, ctx, wrapper, content) -> tuple[dict | None, str | None]:
        """One structured final answer, with one retry on output that does not match the schema.
        -> (parsed wrapper or None, error)"""
        for _ in range(2):
            r = await self._llm(ctx, system=prompts.RESEARCH_SYSTEM, output_schema=wrapper, channel="output",
                                messages=[{"role": "user", "content": content}], max_tokens=32000)
            if r.get("stop_reason") == "refusal":
                return None, "refusal"
            if r.get("valid"):
                return r["parsed"], None
        return None, "invalid_output"

    async def _escalate(self, ctx, inp, schema, output, basis) -> float:
        """Re-research low-confidence fields at the next tier (children), merge results in place."""
        ceiling, nxt = inp.get("escalate_to"), next_tier(ctx["tier"])
        if not ceiling or ceiling not in ORDER or not nxt or ORDER.index(nxt) > ORDER.index(ceiling):
            return 0.0
        fields = low_fields(basis, schema)
        if not fields:
            return 0.0
        try:  # escalation is optional: past the deadline, keep the answer we already have
            if not await self._act("agent_calibrated", nxt, timeout_s=30):
                return 0.0
            return await self._run_children(ctx, inp, schema, output, basis, ceiling, nxt, fields)
        except DeadlineExceeded:
            return 0.0

    async def _run_children(self, ctx, inp, schema, output, basis, ceiling, nxt, fields) -> float:
        # children get at most the time this run has left (minus the finalize reserve), so they end first
        hard = self._hard_remaining_s()
        child_timeout = total_wall_s(nxt, ceiling) if hard is None else min(total_wall_s(nxt, ceiling), hard)
        if child_timeout < MIN_CHILD_S:
            return 0.0
        self._state = "escalating"
        handles = []
        for f in fields:
            child_id = str(uuid.uuid5(uuid.UUID(ctx["run_id"]), f"escalate:{nxt}:{f}"))  # same id on resume
            child_inp = {
                "run_id": child_id, "tenant_id": ctx["tenant_id"], "user_id": ctx["user_id"], "tier": nxt,
                "input": prompts.scoped_task(inp["input"], f, B.get_path(output, f)),
                "output_schema": {"type": "object", "additionalProperties": False, "required": ["value"],
                                  "properties": {"value": B.sub_schema(schema, f)}},
                "escalate_to": ceiling, "connector_ids": inp.get("connector_ids"), "field": "value",
            }
            await self._act("agent_create_child_run", {**child_inp, "parent_run_id": ctx["run_id"],
                                                        "input": {"input": child_inp["input"],
                                                                  "output_schema": child_inp["output_schema"],
                                                                  "field": f}}, timeout_s=30)
            child = ResearchWorkflow(acts=self._acts, deadline_s=child_timeout)
            child._child = True  # not checkpointed: a resumed parent re-runs its children
            self._children.append(child)
            handles.append((f, asyncio.create_task(child.run(child_inp))))
        tasks = [h for _, h in handles]
        try:
            _done, pending = await asyncio.wait(tasks, timeout=self._hard_remaining_s())
        except asyncio.CancelledError:  # the worker is stopping this run: take the children down with it
            for h in tasks:
                h.cancel()
            raise
        if pending:  # past the deadline: stop the children (they finalize as cancelled), keep the parent's answer
            for c in self._children:
                c._request_stop()
            await asyncio.wait(pending, timeout=CHILD_STOP_WAIT_S)
        results = [h.result() if h.done() and not h.cancelled() and h.exception() is None else None
                   for _, h in handles]
        self._children = []
        if self._stop:
            raise Stopped()
        cost = 0.0
        for (f, _), res in zip(handles, results, strict=True):
            if isinstance(res, BaseException) or not isinstance(res, dict):
                continue
            cost += float(res.get("cost_usd") or 0.0)
            if res.get("status") == "completed":
                B.merge_field(output, basis, f, res.get("output") or {}, res.get("basis") or {})
        return cost

    async def _done(self, inp: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        if inp.get("webhook_url"):
            try:
                await self._act("agent_post_webhook", {"url": inp["webhook_url"], "run_id": inp["run_id"],
                                                       "status": result["status"]},
                                timeout_s=30, retries=5, cancellable=False)
            except ActivityError:
                log.warning("webhook delivery failed for run %s", inp["run_id"])
        return result
