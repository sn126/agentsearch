"""ChatTurnWorkflow: one chat turn, run as task `run.chat` keyed `run:<run_id>`, with singleton key
`chat:<session_id>` (one active turn per session).

The API already ran the instant search (agent/fastpath.py) and chose the path; its sources arrive in the input as
S1..Sn. `quick`: one streamed answer from the `quick` stage over the top passages of those sources. `research`: the
agent loop, its first message seeded with those sources. Turns started before the fast path have neither and run
the loop as before."""
import asyncio
import json
from typing import Any

from agentsearch.agent import answer_check, fastpath, prompts
from agentsearch.llm.tiers import TIERS
from agentsearch.workflows.agent_base import (
    TRIM_EXCERPT_CHARS,
    ActivityError,
    AgentBase,
    DeadlineExceeded,
    Stopped,
    error_code,
)

QUICK_THINKING = {"type": "disabled"}  # the gateway drops it for models that cannot turn thinking off


def workflow_id_for(session_id: str) -> str:
    """The singleton key of a session's chat turn (also stored as run.workflow_id)."""
    return f"chat:{session_id}"


class ChatTurnWorkflow(AgentBase):
    """Input: {run_id, tenant_id, user_id, session_id, message, tier, connector_ids?, path?, reason?, sources?,
    counters?, index_generation?}."""

    _question = ""
    _messages: list[dict[str, Any]] | None = None
    _history_len: int | None = None

    def stop(self, run_id: str | None = None) -> None:
        self._request_stop(run_id)

    def status(self) -> dict[str, Any]:
        return self._status()

    async def run(self, inp: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(inp, "chat")
        path = inp.get("path") if inp.get("path") in ("quick", "research") else None
        cp = self._resume_point()
        if cp is not None and cp.get("phase") == "finalize":  # died while finalizing: finish that (idempotent)
            self._restore(cp)
            return await self._finalize(ctx, **{k: v for k, v in cp["finalize"].items()
                                                if k not in ("ctx", "sources", "reservation_id", "cost_usd",
                                                             "index_generation", "llm_calls")})
        if cp is not None:
            self._restore(cp)
            messages: list[dict[str, Any]] = cp["messages"]
            history_len = None
            if cp.get("phase") == "quick":
                return await self._quick(ctx, inp, messages)
        else:
            seed = inp.get("sources") or []
            if seed:
                self._sources = [dict(s) for s in seed]
                self._counters = {**self._counters, **(inp.get("counters") or {})}
                self._index_generation = inp.get("index_generation")
            if path == "quick":
                # the reservation (and history) and the passages of the top sources are independent: overlap them
                start, cs = await asyncio.gather(self._start(ctx, TIERS[ctx["tier"]].wall_s),
                                                 self._quick_context(ctx, inp, seed))
            else:
                start, cs = await self._start(ctx, TIERS[ctx["tier"]].wall_s), None
            if not start.get("ok"):
                return await self._finalize(ctx, "failed", error=start.get("error", "start_failed"), path=path)
            history: list[dict[str, Any]] = start.get("history") or []
            if path == "quick":
                messages = [*history, {"role": "user", "content": prompts.quick_message(inp["message"], cs)}]
                return await self._quick(ctx, inp, messages)
            messages = [*history, {"role": "user", "content": fastpath.seed_message(inp["message"], seed)
                                   + prompts.budget_hint(ctx["tier"])}]
            history_len = len(history)
        status, error, answer, partial_step, end = "completed", None, None, None, None
        self._question, self._messages, self._history_len = inp["message"], messages, history_len
        try:
            end = await self._gather(ctx, messages, prompts.CHAT_SYSTEM)
            if end == "refusal":
                status, error, answer = "failed", "refusal", self._last_text or None
            else:
                history = self._final_history()
                final_msg = prompts.final_chat_message(inp["message"], self._sources,
                                                       TRIM_EXCERPT_CHARS if self._trim_final(ctx) else None)
                if end == "end_turn":
                    answer = self._last_text
                else:  # max_steps / deadline / budget / truncated tool call: a final answer without tools
                    self._state = "answering"
                    r = await self._llm(ctx, system=prompts.CHAT_SYSTEM,
                                        messages=[*history, {"role": "user", "content": final_msg}])
                    answer = r["text"]
                    if r["stop_reason"] == "refusal":
                        status, error = "failed", "refusal"
                # one retry of the answer step when it is empty, or states a count of 0 while citing records of a
                # query that returned some, although the run cites sources (agent/answer_check.py)
                reason = answer_check.chat_retry_reason(answer, self._notes, self._sources) \
                    if status == "completed" else None
                if reason:
                    self._state = "answering"
                    try:
                        r = await self._llm(ctx, system=prompts.CHAT_SYSTEM, messages=[
                            *history, {"role": "user", "content": final_msg + prompts.final_retry_note(reason)}])
                    except ActivityError:  # e.g. the cost limit: keep the first answer
                        r = {"stop_reason": "error", "text": ""}
                    if r["stop_reason"] != "refusal" and (r.get("text") or "").strip() and \
                            answer_check.chat_retry_reason(r["text"], self._notes, self._sources) is None:
                        answer = r["text"]
        except Stopped:
            status, partial_step = "cancelled", self._step
        except DeadlineExceeded:  # keep whatever was written so far (finalize also recovers streamed deltas)
            status, error, answer, partial_step = "failed", "timed_out", self._last_text or None, self._step
        except ActivityError as e:
            status, error, answer, partial_step = "failed", error_code(e), self._last_text or None, self._step
        return await self._finalize(ctx, status, error=error, answer=answer, partial_step=partial_step,
                                    limit=end in ("max_steps", "deadline", "budget"), path=path)

    def _final_history(self) -> list[dict[str, Any]]:
        m = self._messages or []
        return m[:self._history_len] if self._history_len is not None else _history_of(m)

    def _final_prompt_chars(self, trim: bool) -> int:
        if self._messages is None:
            return 0
        msg = prompts.final_chat_message(self._question, self._sources, TRIM_EXCERPT_CHARS if trim else None)
        return len(prompts.CHAT_SYSTEM) + len(json.dumps(self._final_history())) + len(msg)

    async def _quick_context(self, ctx: dict[str, Any], inp: dict[str, Any],
                             seed: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The instant sources with passages from the stored text of the top ones (read as the user, now)."""
        if not seed:
            return []
        try:
            r = await self._act("agent_quick_context", {"ctx": ctx, "question": inp["message"], "sources": seed},
                                timeout_s=20, retries=2)
            return r.get("sources") or seed
        except (Stopped, DeadlineExceeded):
            raise
        except Exception:
            return seed

    async def _quick(self, ctx: dict[str, Any], inp: dict[str, Any],
                     messages: list[dict[str, Any]]) -> dict[str, Any]:
        """One streamed answer, no tools: the `quick` stage reads the passages and cites them as [Sn]."""
        status, error, answer, partial_step = "completed", None, None, None
        try:
            await self._checkpoint("quick", messages=messages)
            self._state = "answering"
            r = await self._llm(ctx, stage="quick", system=prompts.QUICK_SYSTEM, messages=messages,
                                thinking=QUICK_THINKING)
            answer = r["text"]
            self._last_text = answer
            if r["stop_reason"] == "refusal":
                status, error = "failed", "refusal"
        except Stopped:
            status, partial_step = "cancelled", self._step
        except DeadlineExceeded:
            status, error, answer, partial_step = "failed", "timed_out", self._last_text or None, self._step
        except ActivityError as e:
            status, error, answer, partial_step = "failed", error_code(e), self._last_text or None, self._step
        return await self._finalize(ctx, status, error=error, answer=answer, partial_step=partial_step,
                                    path="quick")


def _history_of(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The earlier turns in a resumed run's messages: everything before this turn's user message, which is the
    first user message with plain-string content after which only tool traffic follows."""
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m["role"] == "user" and isinstance(m.get("content"), str):
            return messages[:i]
    return []
