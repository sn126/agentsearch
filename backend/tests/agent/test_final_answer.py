"""The final-answer retry and the cost steering of the agent loop (fake provider: mocked activities, no LLM)."""
import json

import pytest

from agentsearch.agent import answer_check as A
from agentsearch.agent import prompts
from agentsearch.tasks.activity import ApplicationError
from agentsearch.workflows.chat import ChatTurnWorkflow
from agentsearch.workflows.research import ResearchWorkflow

from .test_workflows import MOCK, W, chat_inp, fast_retries, research_inp, run_wf  # noqa: F401 (fixture)
from .test_workflows import llm_step as fake_llm_step
from .test_workflows import tool_call as fake_tool_call

LIST_SCHEMA = {"type": "object", "properties": {"count": {"type": "integer"},
                                                "items": {"type": "array", "items": {"type": "string"}}}}
GOOD = {"count": 2, "items": ["Acme", "Beta"]}
GOOD_BASIS = [{"field": "count", "citations": ["S1", "S2"], "reasoning": "r", "confidence": "high"}]


def _structured(outputs, cost=0.01):
    """agent_llm_step: the gather loop as in test_workflows; structured final calls return `outputs` in order."""
    async def llm_step(p):
        if not p.get("output_schema"):
            return await fake_llm_step(p)
        W.llm_calls.append(p)
        out = {"output": outputs[min(len(W.final_calls), len(outputs) - 1)], "basis": GOOD_BASIS}
        W.final_calls.append(p)
        txt = json.dumps(out)
        return {"content": [{"type": "text", "text": txt}], "stop_reason": "end_turn", "usage": {}, "cost_usd": cost,
                "text": txt, "parsed": out, "valid": True}
    llm_step.__activity_name__ = "agent_llm_step"
    return llm_step


def _reset(**kw):
    W.reset(**kw)
    W.final_calls = []


def _finals():
    return W.final_calls  # the structured / tool-less final answer calls, in order


# ---------------------------------------------------------------- answer_check (pure)

def test_retry_reasons():
    notes, srcs = ["Found Acme [S1] and Beta [S2]."], [{"sid": "S1", "doc_id": "a"}, {"sid": "S2", "doc_id": "b"}]
    assert A.research_retry_reason({"count": 0, "items": []}, notes, srcs) == A.EMPTY
    assert A.research_retry_reason({}, notes, srcs) == A.EMPTY
    # c11: a flag alone is no content
    c11 = {"count": 0, "found": True, "items": [], "amount_usd": 0}
    assert A.research_retry_reason(c11, notes, srcs) == A.EMPTY
    assert A.research_retry_reason({"found": True, "items": ["Acme"], "count": 1}, notes, srcs) is None
    assert A.research_retry_reason({"count": 0, "items": ["Acme", "Beta"]}, notes, srcs) == A.COUNT_ZERO
    assert A.research_retry_reason({"vendors": {"num_vendors": 0, "names": ["Acme"]}}, notes, srcs) == A.COUNT_ZERO
    assert A.research_retry_reason(GOOD, notes, srcs) is None
    assert A.research_retry_reason({"amount": 0, "items": ["Acme"]}, notes, srcs) is None  # not a count field
    # nothing found: no citations in the notes, no query records -> an empty answer is right, no retry
    assert A.research_retry_reason({"count": 0, "items": []}, ["Nothing matched."], srcs) is None
    # citations of a dropped source do not count as evidence
    dropped = [{**s, "dropped": True} for s in srcs]
    assert A.research_retry_reason({}, notes, dropped) is None
    # a query that returned records is evidence even when the notes cite nothing
    lg = {"qid": "q", "count": 2, "record_sids": [["S1"], ["S2"]], "aggregate": "list"}
    with_query = [{**srcs[0], "fact_ledgers": [lg]}, srcs[1]]
    assert A.research_retry_reason({}, [], with_query) == A.EMPTY
    # chat: empty, or a stated 0 beside cited records of a query that returned some
    assert A.chat_retry_reason("", notes, srcs) == A.EMPTY
    assert A.chat_retry_reason("There are 0 such invoices: [S1] [S2].", [], with_query) == A.COUNT_ZERO
    assert A.chat_retry_reason("There are two invoices [S1] [S2].", [], with_query) is None
    assert A.chat_retry_reason("No invoice matched.", ["No invoice matched."], srcs) is None


# ---------------------------------------------------------------- research final call

async def _research(outputs, tier="base", notes_cite=True):
    _reset()
    if not notes_cite:
        async def llm_step(p):
            r = await _structured(outputs)(p)
            if not p.get("output_schema") and r.get("stop_reason") == "end_turn":
                r = {**r, "text": "Nothing relevant found.",
                     "content": [{"type": "text", "text": "Nothing relevant found."}]}
            return r
        llm_step.__activity_name__ = "agent_llm_step"
    else:
        llm_step = _structured(outputs)
    inp = research_inp(tier, output_schema=LIST_SCHEMA)
    r = await run_wf(ResearchWorkflow, inp, overrides=[llm_step])
    return r, W.finalized[-1]


@pytest.mark.parametrize("first", [{"count": 0, "items": []}, {"count": 0, "items": ["Acme", "Beta"]}],
                         ids=["empty", "count_zero"])
async def test_research_retries_a_bad_final_answer_once_and_meters_it(first):
    r, f = await _research([first, GOOD])
    assert r["status"] == "completed" and f["output"] == GOOD
    assert len(_finals()) == 2
    retry = _finals()[1]["messages"][0]["content"]
    assert retry.startswith(_finals()[0]["messages"][0]["content"]) and "Your previous answer" in retry
    assert f["cost_usd"] == pytest.approx(0.01 + 0.02 + 0.01 * 2)  # gather (tool step, notes) + both final calls


async def test_research_retries_at_most_once_and_keeps_the_first():
    first = {"count": 0, "items": ["Acme", "Beta"]}
    r, f = await _research([first, {"count": 0, "items": []}, GOOD])
    assert len(_finals()) == 2  # one retry, never a third final call
    assert r["status"] == "completed" and f["output"] == first


async def test_a_failed_retry_keeps_the_first_answer():
    first = {"count": 0, "items": ["Acme", "Beta"]}
    _reset()
    inner = _structured([first])

    async def llm_step(p):
        if p.get("output_schema") and W.final_calls:
            raise ApplicationError("cost limit", type="run_limit_reached", non_retryable=True)
        return await inner(p)
    llm_step.__activity_name__ = "agent_llm_step"
    r = await run_wf(ResearchWorkflow, research_inp("base", output_schema=LIST_SCHEMA), overrides=[llm_step])
    assert r["status"] == "completed" and W.finalized[-1]["output"] == first


async def test_research_no_retry_for_a_good_answer_or_without_evidence():
    _, f = await _research([GOOD, GOOD])
    assert len(_finals()) == 1 and f["output"] == GOOD
    _, f = await _research([{"count": 0, "items": []}, GOOD], notes_cite=False)
    assert len(_finals()) == 1 and f["output"] == {"count": 0, "items": []}


# ---------------------------------------------------------------- chat final answer

def _chat_llm(final_texts):
    """Gather as in test_workflows; the tool-less final calls answer `final_texts` in order."""
    async def llm_step(p):
        if p.get("tools"):
            return await fake_llm_step(p)
        W.llm_calls.append(p)
        txt = final_texts[min(len(W.final_calls), len(final_texts) - 1)]
        W.final_calls.append(p)
        return {"content": [{"type": "text", "text": txt}], "stop_reason": "end_turn", "usage": {},
                "cost_usd": 0.01, "text": txt}
    llm_step.__activity_name__ = "agent_llm_step"
    return llm_step


async def test_chat_retries_an_empty_final_answer_once():
    _reset(always_tool=True, tool_text="Looking at [S1].")
    inp = chat_inp("lite")
    r = await run_wf(ChatTurnWorkflow, inp, overrides=[_chat_llm(["", "Two invoices [S1] [S2]."])])
    assert r["status"] == "completed"
    assert len(_finals()) == 2 and "Your previous answer came back empty" in \
        _finals()[1]["messages"][-1]["content"]
    f = W.finalized[0]
    assert f["answer"] == "Two invoices [S1] [S2]." and f["cost_usd"] == pytest.approx(0.05)


async def test_chat_retries_a_zero_count_beside_query_records_at_most_once():
    lg = {"qid": "q", "doc_type": "invoice", "filters": [], "aggregate": "list", "field": None, "group_by": None,
          "count": 2, "record_sids": [["S1"], ["S2"]], "groups": [], "ok": True}

    async def tool_call(p):
        r = await fake_tool_call(p)
        r["sources"][0]["fact_ledgers"] = [lg]
        return r
    tool_call.__activity_name__ = "agent_tool_call"
    bad = "There are 0 invoices: [S1] [S2]."
    _reset(always_tool=True)
    r = await run_wf(ChatTurnWorkflow, chat_inp("lite"), overrides=[_chat_llm([bad, bad, "x"]), tool_call])
    assert r["status"] == "completed" and len(_finals()) == 2  # one retry only
    assert W.finalized[0]["answer"].startswith(bad)
    _reset(always_tool=True)
    await run_wf(ChatTurnWorkflow, chat_inp("lite"), overrides=[_chat_llm([bad, "There are two [S1] [S2]."]),
                                                                tool_call])
    assert W.finalized[0]["answer"].startswith("There are two")


# ---------------------------------------------------------------- lite cost steering

def test_lite_prompts_steer_to_the_query_tool():
    assert "query_documents" in prompts.budget_hint("lite") and prompts.budget_hint("base") == ""
    assert prompts.query_done_hint("lite") and prompts.query_done_hint("core") == ""


async def test_lite_first_message_carries_the_budget_hint():
    _reset()
    await run_wf(ResearchWorkflow, research_inp("lite"))
    assert "Budget:" in W.llm_calls[0]["messages"][0]["content"]
    _reset()
    await run_wf(ResearchWorkflow, research_inp("base"))
    assert "Budget:" not in W.llm_calls[0]["messages"][0]["content"]


async def test_near_the_cost_cap_the_run_answers_instead_of_gathering():
    """lite cap $0.05: after a $0.02 gather step, another step plus the answer would not fit -> answer now."""
    _reset(always_tool=True)

    async def llm_step(p):
        r = await _structured([GOOD])(p)
        return {**r, "cost_usd": 0.02} if p.get("tools") else r
    llm_step.__activity_name__ = "agent_llm_step"
    r = await run_wf(ResearchWorkflow, research_inp("lite", output_schema=LIST_SCHEMA), overrides=[llm_step])
    assert r["status"] == "completed" and W.finalized[0]["output"] == GOOD
    assert len(W.tool_calls) == 1 and len(_finals()) == 1  # one gather step, then the final answer
    assert W.finalized[0]["cost_usd"] == pytest.approx(0.03)


async def test_a_gather_step_refused_for_the_cost_limit_still_answers():
    def refusing(after):
        async def llm_step(p):
            if p.get("tools") and p["step"] > after:
                raise ApplicationError("the run's per-run cost limit is spent", type="run_limit_reached",
                                       non_retryable=True)
            return await _structured([GOOD])(p)
        llm_step.__activity_name__ = "agent_llm_step"
        return llm_step

    _reset(always_tool=True)
    r = await run_wf(ResearchWorkflow, research_inp("lite", output_schema=LIST_SCHEMA), overrides=[refusing(1)])
    assert r["status"] == "completed" and W.finalized[0]["output"] == GOOD and len(_finals()) == 1
    _reset(always_tool=True)  # refused before anything was found: the run fails as before
    r = await run_wf(ResearchWorkflow, research_inp("lite", output_schema=LIST_SCHEMA), overrides=[refusing(0)])
    assert r["status"] == "failed" and W.finalized[0]["error"] == "run_limit_reached"
    _reset(always_tool=True)  # chat: the limit path writes the answer, flagged as limited
    r = await run_wf(ChatTurnWorkflow, chat_inp("lite"), overrides=[refusing(1)])
    f = W.finalized[0]
    assert r["status"] == "completed" and f["answer"].startswith("Answer [S1]") and f["limit"] is True


# ---------------------------------------------------------------- final reserve priced as the gateway prices it

SONNET = [2e-6, 1e-5]  # USD per token: uncached input, output
PRICES = {"answer": SONNET, "extract": SONNET}


def _priced(step_cost):
    """Gather steps report the final-call prices (agent/loop.final_prices) and cost `step_cost`."""
    async def llm_step(p):
        r = await _structured([GOOD])(p)
        return {**r, "cost_usd": step_cost, "final_prices": PRICES} if p.get("tools") else r
    llm_step.__activity_name__ = "agent_llm_step"
    return llm_step


async def test_the_final_reserve_stops_gathering_where_one_step_of_reserve_would_not():
    """Steps of $0.01 at lite ($0.05): the old one-step reserve let a third step run; the final call as the gateway
    prices it (prompt at the uncached rate + 2000 output tokens, about $0.023 here) stops after the second."""
    _reset(always_tool=True)
    r = await run_wf(ResearchWorkflow, research_inp("lite", output_schema=LIST_SCHEMA), overrides=[_priced(0.01)])
    assert r["status"] == "completed" and W.finalized[0]["output"] == GOOD
    assert len(W.tool_calls) == 2 and len(_finals()) == 1
    _reset(always_tool=True)
    # chat reserves 1500 output tokens (about $0.018 here): at $0.012 a step, the old rule allowed a third step
    await run_wf(ChatTurnWorkflow, chat_inp("lite"), overrides=[_priced(0.012)])
    assert len(W.tool_calls) == 2 and W.finalized[0]["limit"] is True
    _reset(always_tool=True)  # base ($0.25) has room: all its steps run
    await run_wf(ResearchWorkflow, research_inp("base", output_schema=LIST_SCHEMA), overrides=[_priced(0.01)])
    assert len(W.tool_calls) == 6


def _research_state(cost):
    wf = ResearchWorkflow(acts={})
    wf._research_task, wf._schema = "List the vendors.", LIST_SCHEMA
    wf._sources = [{"sid": f"S{i}", "doc_id": f"d{i}", "title": "t", "excerpt": "x" * 3000} for i in range(1, 7)]
    wf._notes, wf._final_prices, wf._cost = ["Vendors [S1] [S2]."], PRICES, cost
    return wf


def test_the_final_prompt_is_trimmed_only_when_the_full_one_would_not_fit():
    wf = _research_state(cost=0.01)
    full, trimmed = wf._final_estimate(trim=False), wf._final_estimate(trim=True)
    assert trimmed < full
    assert not wf._trim_final({"tier": "lite"})  # $0.01 spent: the full prompt fits
    assert "x" * 3000 in wf._final_content(wf._trim_final({"tier": "lite"}))
    wf._cost = 0.05 - (full + trimmed) / 2  # between the two estimates: trim
    assert wf._trim_final({"tier": "lite"})
    content = wf._final_content(True)
    assert "x" * 301 not in content and "x" * 300 + " ..." in content and "Vendors [S1] [S2]." in content
    assert not wf._trim_final({"tier": "base"})
    # an unpriced (or fake) model: no estimate, no trimming; the steering falls back to one step of reserve
    wf._final_prices = {}
    assert wf._final_estimate(trim=False) is None and not wf._trim_final({"tier": "lite"})


def test_final_prices_come_from_the_routing_of_the_final_stages():
    from agentsearch.agent.loop import final_prices
    out = final_prices("lite")
    assert set(out) <= {"answer", "extract"}
    for i, o in out.values():
        assert 0 < i < o


assert MOCK  # the mocked activities register on import
