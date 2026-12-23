"""ChatTurnWorkflow / ResearchWorkflow logic with mocked activities (run in-process, no task table)."""
import asyncio
import json
import uuid

import pytest

from agentsearch.tasks import activity
from agentsearch.workflows import agent_base
from agentsearch.workflows.chat import ChatTurnWorkflow
from agentsearch.workflows.research import ResearchWorkflow, low_fields, verify_candidates


class World:
    """Scripted activity behaviour + recorded calls."""

    def __init__(self):
        self.reset()

    def reset(self, **kw):
        self.budget_ok = kw.get("budget_ok", True)
        self.always_tool = kw.get("always_tool", False)
        self.hang = kw.get("hang", False)
        self.calibrated = kw.get("calibrated", True)
        self.drop = kw.get("drop", [])
        self.tool_mode = kw.get("tool_mode")  # None | "fail" (always raises) | "hang" (until cancelled)
        self.tool_text = kw.get("tool_text", "")  # text the model writes alongside its tool call
        self.llm_calls, self.tool_calls, self.finalized, self.verified, self.children, self.webhooks = (
            [], [], [], [], [], [])
        self.started = asyncio.Event()


W = World()


class _Acts:
    """Collects mocks by activity name (never touches the real activity registry)."""

    def __init__(self):
        self.by_name = {}

    def defn(self, name):
        def wrap(f):
            self.by_name[name] = f
            f.__activity_name__ = name
            return f
        return wrap


MOCK = _Acts()


def _has_tool_result(msg):
    c = msg.get("content")
    return isinstance(c, list) and any(b.get("type") == "tool_result" for b in c)


@MOCK.defn("agent_start_run")
async def start_run(ctx):
    if not W.budget_ok:
        return {"ok": False, "error": "budget_exhausted", "history": []}
    hist = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "before"}] \
        if ctx["kind"] == "chat" else []
    return {"ok": True, "reservation_id": "res-" + ctx["run_id"], "amount_usd": 0.05, "history": hist}


@MOCK.defn("agent_llm_step")
async def llm_step(p):
    W.llm_calls.append(p)
    if W.hang:
        W.started.set()
        while True:  # until cancelled
            activity.heartbeat()
            await asyncio.sleep(0.05)
    if p.get("output_schema"):
        props = p["output_schema"]["properties"]["output"]["properties"]
        if "value" in props:  # escalated child
            out = {"output": {"value": "better"}, "basis": [
                {"field": "value", "citations": ["S1"], "reasoning": "child", "confidence": "high"}]}
        else:
            out = {"output": {"name": "Acme", "tags": ["x"]}, "basis": [
                {"field": "name", "citations": ["S1", "S2"], "reasoning": "r", "confidence": "high"},
                {"field": "tags.0", "citations": ["S1"], "reasoning": "", "confidence": "low"}]}
        txt = json.dumps(out)
        return {"content": [{"type": "text", "text": txt}], "stop_reason": "end_turn", "usage": {}, "cost_usd": 0.01,
                "text": txt, "parsed": out, "valid": True}
    if p.get("tools") and (W.always_tool or not _has_tool_result(p["messages"][-1])):
        tu = {"type": "tool_use", "id": f"tu{p['step']}", "name": "search", "input": {"objective": "q"}}
        return {"content": [{"type": "thinking", "thinking": "", "signature": "sig"}, tu],
                "stop_reason": "tool_use", "usage": {}, "cost_usd": 0.01, "text": W.tool_text}
    txt = "Answer [S1] and [S2].\nConfidence: high"
    return {"content": [{"type": "text", "text": txt}], "stop_reason": "end_turn", "usage": {}, "cost_usd": 0.02,
            "text": txt}


@MOCK.defn("agent_tool_call")
async def tool_call(p):
    W.tool_calls.append(p)
    if W.tool_mode == "fail":
        raise RuntimeError("ReadTimeout from the reranker")
    if W.tool_mode == "hang":
        while True:  # a reranker that never answers; heartbeats so the cancel reaches it
            activity.heartbeat()
            await asyncio.sleep(0.5)
    n = len(p["sources"])
    new = [{"sid": f"S{n + i + 1}", "doc_id": f"d{n + i + 1}", "doc_version": 1, "chunk_ids": [f"d{n + i + 1}#1#0"],
            "title": "t", "uri": None, "excerpt": "e"} for i in range(2)]
    return {"tool_result": {"type": "tool_result", "tool_use_id": p["tool_use"]["id"], "content": "[S1] e"},
            "sources": p["sources"] + new, "counters": p["counters"], "index_generation": "as_chunks_v1"}


@MOCK.defn("agent_finalize")
async def finalize(p):
    W.finalized.append(p)
    return {"status": p["status"], "output": p.get("output") or ({"answer": p.get("answer")} if p.get("answer")
                                                                  else None),
            "basis": p.get("basis"), "cost_usd": p["cost_usd"]}


@MOCK.defn("agent_verify_sources")
async def verify_sources(p):
    W.verified.append(p)
    return {"dropped": [s["sid"] for s in p["sources"] if s["sid"] in W.drop], "results": []}


@MOCK.defn("agent_calibrated")
async def calibrated(tier):
    return W.calibrated


@MOCK.defn("agent_create_child_run")
async def create_child_run(p):
    W.children.append(p)
    return p["run_id"]


@MOCK.defn("agent_post_webhook")
async def post_webhook(p):
    W.webhooks.append(p)
    return 200


ACTS = [start_run, llm_step, tool_call, finalize, verify_sources, calibrated, create_child_run, post_webhook]


def acts(overrides=None) -> dict:
    return {**MOCK.by_name, **{f.__activity_name__: f for f in overrides or []}}


async def run_wf(cls, inp, deadline_s=None, overrides=None):
    return await cls(acts=acts(overrides), deadline_s=deadline_s).run(inp)


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    """Activity retry backoff (1 s, 2 s, ...) in milliseconds: the tests are about outcomes, not waiting."""
    real = activity.call

    async def call(*a, **k):
        k["initial_s"] = 0.01
        return await real(*a, **k)

    monkeypatch.setattr(activity, "call", call)


def chat_inp(tier="base"):
    return {"run_id": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4()), "user_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()), "message": "what is revenue?", "tier": tier}


async def test_chat_happy_path():
    W.reset()
    inp = chat_inp()
    r = await run_wf(ChatTurnWorkflow, inp)
    assert r["status"] == "completed"
    assert len(W.llm_calls) == 2 and len(W.tool_calls) == 1
    first = W.llm_calls[0]
    assert first["reservation_id"] == "res-" + inp["run_id"] and first["messages"][0]["content"] == "earlier"
    second = W.llm_calls[1]["messages"]
    assert second[-2]["content"][0]["type"] == "thinking"  # assistant blocks passed back verbatim
    assert second[-1]["content"][0]["type"] == "tool_result"
    f = W.finalized[0]
    assert f["status"] == "completed" and f["answer"].startswith("Answer [S1]")
    assert [s["sid"] for s in f["sources"]] == ["S1", "S2"] and f["index_generation"] == "as_chunks_v1"
    assert f["cost_usd"] == pytest.approx(0.03)


async def test_chat_budget_exhausted():
    W.reset(budget_ok=False)
    inp = chat_inp()
    r = await run_wf(ChatTurnWorkflow, inp)
    assert r["status"] == "failed" and W.llm_calls == []
    assert W.finalized[0]["error"] == "budget_exhausted" and W.finalized[0]["reservation_id"] is None


async def test_chat_max_steps_then_final_answer():
    W.reset(always_tool=True)
    inp = chat_inp("lite")  # max_steps 3
    r = await run_wf(ChatTurnWorkflow, inp)
    assert r["status"] == "completed"
    assert len(W.llm_calls) == 4 and len(W.tool_calls) == 3
    final = W.llm_calls[-1]
    assert not final.get("tools") and "Sources:" in final["messages"][-1]["content"]
    assert "[S6]" in final["messages"][-1]["content"]
    assert W.finalized[0]["limit"] is True  # ended at max_steps: the web offers "Continue with more sources"


def test_limit_reached_rule():
    from agentsearch.workflows.activities import limit_reached
    read, listed = {"sid": "S1"}, {"sid": "S2", "listed": True}
    assert limit_reached([], 16, True)
    assert limit_reached([read] * 2, 2, False)  # read as many as the tier allows
    assert not limit_reached([read, listed], 2, False)  # listed-only sources do not count as read
    assert not limit_reached([read], None, False)


async def test_chat_stop_signal_cancels_with_partial():
    W.reset(hang=True)
    inp = chat_inp()
    wf = ChatTurnWorkflow(acts=acts())
    h = asyncio.create_task(wf.run(inp))
    await asyncio.wait_for(W.started.wait(), 10)
    q = wf.status()
    assert q["state"] == "thinking" and q["step"] == 1
    wf.stop()
    r = await asyncio.wait_for(h, 10)
    assert r["status"] == "cancelled"
    f = W.finalized[0]
    assert f["status"] == "cancelled" and f["partial_step"] == 1 and f["reservation_id"]


def research_inp(tier="core", **kw):
    return {"run_id": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4()), "user_id": str(uuid.uuid4()),
            "tier": tier, "input": "Who is Acme?",
            "output_schema": {"type": "object", "properties": {"name": {"type": "string"},
                                                              "tags": {"type": "array", "items": {"type": "string"}}}},
            **kw}


async def test_research_verify_final_escalate_webhook():
    W.reset(drop=["S2"])
    inp = research_inp("core", escalate_to="pro", webhook_url="http://hook")
    r = await run_wf(ResearchWorkflow, inp)
    assert r["status"] == "completed"
    # verification ran before the final call; S2 dropped from the final context and basis
    assert [s["sid"] for s in W.verified[0]["sources"]] == ["S1", "S2"]
    final = next(c for c in W.llm_calls if c.get("output_schema") and "name" in
                 c["output_schema"]["properties"]["output"]["properties"])
    assert "[S1]" in final["messages"][0]["content"] and "[S2]" not in final["messages"][0]["content"]
    assert final["output_schema"]["required"] == ["output", "basis"]
    f = next(x for x in W.finalized if x["ctx"]["run_id"] == inp["run_id"])
    assert [c["sid"] for c in f["basis"]["name"]["citations"]] == ["S1"]
    # low-confidence tags.0 escalated to pro and merged back
    assert len(W.children) == 1 and W.children[0]["tier"] == "pro" and W.children[0]["input"]["field"] == "tags.0"
    assert f["output"] == {"name": "Acme", "tags": ["better"]}
    assert f["basis"]["tags.0"]["confidence"] == "high" and f["basis"]["tags.0"]["reasoning"] == "child"
    assert f["children_cost_usd"] > 0
    assert W.webhooks == [{"url": "http://hook", "run_id": inp["run_id"], "status": "completed"}]


async def test_research_no_escalation_when_uncalibrated_and_no_verify_below_core():
    W.reset(calibrated=False)
    inp = research_inp("base", escalate_to="core")
    r = await run_wf(ResearchWorkflow, inp)
    assert r["status"] == "completed" and W.children == [] and W.verified == [] and W.webhooks == []
    assert W.finalized[0]["basis"]["tags.0"]["confidence"] == "low"


async def test_research_budget_exhausted_posts_webhook():
    W.reset(budget_ok=False)
    inp = research_inp("lite", webhook_url="http://hook")
    r = await run_wf(ResearchWorkflow, inp)
    assert r["status"] == "failed" and W.finalized[0]["error"] == "budget_exhausted"
    assert W.webhooks[0]["status"] == "failed"


def test_helpers():
    srcs = [{"sid": f"S{i}"} for i in range(1, 8)]
    assert [s["sid"] for s in verify_candidates(srcs, ["see [S6] and [S2]"])] == ["S6", "S2", "S1", "S3", "S4"]
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    assert low_fields({"a": {"confidence": "low"}, "b": {"confidence": "low"}, "c": {"confidence": "high"}},
                      schema) == ["a"]


async def test_chat_tool_keeps_failing_is_tool_failed():
    W.reset(tool_mode="fail", tool_text="Looking it up")
    inp = chat_inp()
    r = await run_wf(ChatTurnWorkflow, inp, deadline_s=180)
    assert r["status"] == "failed"
    assert len(W.tool_calls) == 3  # retried, then given up
    f = W.finalized[0]
    assert f["status"] == "failed" and f["error"] == "tool_failed"
    assert f["answer"] == "Looking it up" and f["reservation_id"] == "res-" + inp["run_id"]


async def test_chat_hard_deadline_finalizes_before_execution_timeout():
    """A tool that never returns (the production ReadTimeout loop): the run must finalize as timed_out, with
    its partial answer and reservation, well before its task deadline (where the worker would step in)."""
    W.reset(tool_mode="hang", tool_text="Partial: revenue grew")
    inp = chat_inp("lite")
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    # deadline 13 s: hard deadline = 13 s - 10 s finalize reserve = 3 s
    r = await asyncio.wait_for(run_wf(ChatTurnWorkflow, inp, deadline_s=13), 13)
    took = loop.time() - t0
    assert 3 <= took < 3 + agent_base.CANCEL_WAIT_S + 2  # finalized at the hard deadline, inside the reserve
    assert r["status"] == "failed"
    f = W.finalized[0]
    assert f["status"] == "failed" and f["error"] == "timed_out"
    assert f["answer"] == "Partial: revenue grew" and f["partial_step"] == 1
    assert f["reservation_id"] == "res-" + inp["run_id"]


async def test_research_hard_deadline_is_timed_out():
    W.reset(tool_mode="hang")
    inp = research_inp("lite", webhook_url="http://hook")
    r = await asyncio.wait_for(run_wf(ResearchWorkflow, inp, deadline_s=13), 13)
    assert r["status"] == "failed" and W.finalized[0]["error"] == "timed_out"
    assert W.webhooks[0]["status"] == "failed"


def test_error_codes_are_documented():
    from agentsearch.runerrors import MESSAGES, error_obj
    from agentsearch.tasks.activity import ActivityError, ApplicationError
    from agentsearch.workflows.agent_base import error_code

    def act_err(activity_type, cause):
        return ActivityError(activity_type, cause)

    # a raw exception class name (httpx ReadTimeout) never leaks as a code
    assert error_code(act_err("agent_tool_call", ApplicationError("x", type="ReadTimeout"))) == "tool_failed"
    assert error_code(act_err("agent_llm_step", ApplicationError("x", type="llm_http_529"))) == "llm_http_529"
    assert error_code(act_err("agent_llm_step", ApplicationError("x", type="ConnectError"))) == "llm_failed"
    assert error_code(act_err("agent_verify_sources", ApplicationError("x", type="KeyError"))) == "internal_error"
    for code in ("timed_out", "tool_failed", "abandoned", "llm_failed"):
        assert code in MESSAGES and error_obj(code)["message"] == MESSAGES[code]
    assert error_obj("llm_http_500")["message"] != "llm_http_500"
