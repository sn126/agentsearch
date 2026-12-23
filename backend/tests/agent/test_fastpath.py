"""Chat fast path, no infra: the escalation classifier, the quick stage's routing and request shape, the quick and
seeded research paths of ChatTurnWorkflow (mocked activities), the instant events' order, the quick context."""
import json
import uuid

import pytest

from agentsearch.agent import fastpath, prompts
from agentsearch.agent.fastpath import classify
from agentsearch.config import REPO_ROOT
from agentsearch.workflows.chat import ChatTurnWorkflow

from .test_workflows import MOCK, W, acts, fast_retries  # noqa: F401 - fixture re-export

# ---------------------------------------------------------------- classifier


def _company_questions():
    p = REPO_ROOT / "evals" / "company" / "questions.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


@pytest.mark.parametrize("q", _company_questions(), ids=lambda q: q["id"])
def test_company_eval_questions_route_by_shape(q):
    """Look-ups take the quick path; every enumeration/aggregation and multihop question goes to the research loop
    (the fast path must never answer what it cannot do completely)."""
    want = "quick" if q["shape"] == "semantic" else "research"
    assert classify(q["question"]).path == want, classify(q["question"])


@pytest.mark.parametrize("text,reason", [
    ("List all vendors with a signed MSA.", "enumeration"),
    ("How many customer invoices are overdue?", "count"),
    ("What is the total amount invoiced to Acme across all invoices?", "aggregation"),
    ("Which customers signed a pilot in 2024?", "enumeration"),
    ("Who signed the largest contract, and when?", "superlative"),
    ("Compare the 2025 and 2026 travel policies", "comparison"),
    ("How many minutes longer did INC-2291 last than INC-2347?", "comparison"),
    ("Which vendor rated High risk is also in a legal dispute with us?", "multihop"),
    ("Summarize INC-2291 and INC-2347", "multihop"),
])
def test_research_rules(text, reason):
    assert classify(text) == fastpath.Route("research", reason)


@pytest.mark.parametrize("text", [
    "What is the daily meal allowance when travelling?",
    "How many seats does the Austin office hold?",
    "Within how many hours must a critical CVE be fixed?",
    "What is the total on purchase order PO-2025-002?",
    "How much is the one-time home-office stipend for new employees?",
    "Who leads the Search team?",
])
def test_lookups_stay_quick(text):
    assert classify(text) == fastpath.Route("quick", "lookup")


def test_follow_ups_modes_and_continue():
    assert classify("what about the other one?", has_history=True).reason == "follow_up"
    assert classify("And for 2025?", has_history=True).reason == "follow_up"
    assert classify("Who signed it?", has_history=True).reason == "follow_up"
    assert classify("Who leads the Search team?", has_history=True).path == "quick"
    assert classify("Who signed it?", has_history=False).path == "quick"  # no conversation to refer to
    assert classify("Who leads the Search team?", mode="research") == fastpath.Route("research", "requested")
    assert classify("List all vendors", mode="quick") == fastpath.Route("quick", "requested")
    cont = "Continue: read the documents you could not read before (the ones you named as not read), then update"
    assert classify(cont).reason == "continue"
    assert classify("x " * 300).reason == "long"


# ---------------------------------------------------------------- quick stage routing and request


def test_quick_stage_routes_to_haiku_low_effort_at_every_tier():
    from agentsearch.llm import routing as R

    r = R.build(preset="t1", measured={})
    assert "quick" in R.STAGES and not r.problems()
    for tier in R.RUN_TIERS:
        c = r.choose("quick", tier)
        assert (c.model, c.effort, c.max_tokens) == (R.HAIKU, "low", 2048)
    assert r.choose("plan", "base").effort is None  # other stages keep the tier's effort
    # a models-file override keeps the stage's default effort unless it names one
    r2 = R.build({"stages": {"quick": {"default": "claude-sonnet-5-5"}}}, preset="t1", measured={})
    assert (r2.choose("quick", "base").model, r2.choose("quick", "base").effort) == ("claude-sonnet-5-5", "low")
    r3 = R.build({"stages": {"quick": {"default": {"model": "claude-sonnet-5-5", "effort": "medium"}}}},
                 preset="t1", measured={})
    assert r3.choose("quick", "lite").effort == "medium"
    assert R.stage_for({"stage": "quick", "tools": None}) == "quick"


def test_quick_request_shape(monkeypatch):
    from agentsearch.agent import loop
    from agentsearch.llm import routing as R

    R.use(R.build(preset="t1", measured={}))
    try:
        req = loop.build_request({"tier": "base", "stage": "quick", "messages": [{"role": "user", "content": "q"}],
                                  "system": prompts.QUICK_SYSTEM, "thinking": {"type": "disabled"}})
    finally:
        R.use(None)
    assert req["model"] == "claude-haiku-5-5" and req["max_tokens"] == 2048
    assert req["output_config"] == {"effort": "low"} and req["thinking"] == {"type": "disabled"}
    assert "tools" not in req


def test_gateway_keeps_disabled_thinking_only_where_allowed():
    from agentsearch.llm.capabilities import KNOWN_MODELS
    from agentsearch.llm.providers import CallContext, prepare_body

    body = {"model": "x", "max_tokens": 10, "messages": [], "thinking": {"type": "disabled"}}
    for model, kept in (("claude-haiku-5-5", True), ("claude-sonnet-5-5", False), ("claude-opus-5-5", False)):
        ctx = CallContext(spec=KNOWN_MODELS[model], endpoint=None, tier="base") \
            if "spec" in CallContext.__dataclass_fields__ else None
        if ctx is None:
            pytest.skip("CallContext shape changed")
        b = prepare_body({**body, "model": model}, ctx)
        assert ("thinking" in b) is kept, model


# ---------------------------------------------------------------- workflow: quick and seeded research paths


QUICK_CTX_CALLS: list[dict] = []


@MOCK.defn("agent_quick_context")
async def quick_context(p):
    QUICK_CTX_CALLS.append(p)
    return {"sources": [{**s, "excerpt": f"passage of {s['doc_id']}"} for s in p["sources"]]}


def seed(n=3):
    return [{"sid": f"S{i}", "doc_id": f"c:doc{i}", "doc_version": 1, "chunk_ids": [f"c:doc{i}#1#0"],
             "title": f"Doc {i}", "uri": None, "excerpt": f"excerpt {i}"} for i in range(1, n + 1)]


def inp(path, sources, message="What are the payment terms?"):
    return {"run_id": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4()), "user_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()), "message": message, "tier": "lite", "path": path, "reason": "lookup",
            "sources": sources, "counters": {"sources_considered": len(sources), "sources_read": len(sources)},
            "index_generation": "as_chunks_v1"}


async def test_quick_path_one_call_no_tools_cites_instant_sources():
    W.reset()
    QUICK_CTX_CALLS.clear()
    i = inp("quick", seed())
    r = await ChatTurnWorkflow(acts=acts([quick_context])).run(i)
    assert r["status"] == "completed"
    assert W.tool_calls == [] and len(W.llm_calls) == 1 and len(QUICK_CTX_CALLS) == 1
    call = W.llm_calls[0]
    assert call["stage"] == "quick" and call["system"] == prompts.QUICK_SYSTEM and not call.get("tools")
    assert call["thinking"] == {"type": "disabled"}
    assert call["messages"][0]["content"] == "earlier"  # history comes first
    last = call["messages"][-1]["content"]
    assert "[S1] Doc 1" in last and "passage of c:doc1" in last and last.endswith("Question: " + i["message"])
    f = W.finalized[0]
    assert f["path"] == "quick" and [s["sid"] for s in f["sources"]] == ["S1", "S2", "S3"]
    assert f["sources"][0]["excerpt"] == "excerpt 1"  # the stored sources keep the search excerpt
    assert f["index_generation"] == "as_chunks_v1" and f["answer"].startswith("Answer [S1]")


async def test_quick_path_without_context_falls_back_to_excerpts():
    W.reset()

    @MOCK.defn("agent_quick_context")
    async def broken(p):
        raise RuntimeError("object store down")

    try:
        r = await ChatTurnWorkflow(acts=acts([broken])).run(inp("quick", seed(2)))
    finally:
        MOCK.by_name["agent_quick_context"] = quick_context
    assert r["status"] == "completed" and "excerpt 2" in W.llm_calls[0]["messages"][-1]["content"]


async def test_research_path_is_seeded_with_the_instant_sources():
    W.reset()
    i = inp("research", seed(2), "List all vendors with a signed MSA")
    r = await ChatTurnWorkflow(acts=acts([quick_context])).run(i)
    assert r["status"] == "completed"
    first = W.llm_calls[0]
    assert first.get("tools") and first.get("stage") is None  # the agent loop as before
    content = first["messages"][-1]["content"]
    assert content.startswith(i["message"]) and "<initial_search_results>" in content and "[S2] Doc 2" in content
    # the loop's own searches number after the seeded sources
    assert [s["sid"] for s in W.finalized[0]["sources"]] == ["S1", "S2", "S3", "S4"]
    assert W.finalized[0]["path"] == "research"


async def test_turn_without_fast_path_input_runs_the_loop_unchanged():
    W.reset()
    i = inp(None, [])
    for k in ("path", "reason", "sources", "counters", "index_generation"):
        i.pop(k)
    r = await ChatTurnWorkflow(acts=acts([quick_context])).run(i)
    from agentsearch.agent.prompts import budget_hint
    assert r["status"] == "completed"
    assert W.llm_calls[0]["messages"][-1]["content"] == i["message"] + budget_hint(i["tier"])  # lite: + the hint
    assert W.finalized[0]["path"] is None


async def test_quick_path_budget_exhausted_fails_without_llm_call():
    W.reset(budget_ok=False)
    r = await ChatTurnWorkflow(acts=acts([quick_context])).run(inp("quick", seed()))
    assert r["status"] == "failed" and W.llm_calls == [] and W.finalized[0]["error"] == "budget_exhausted"


# ---------------------------------------------------------------- finalize, context, events


def test_chat_output_marks_path_and_skips_limit_for_quick():
    from agentsearch.workflows.activities import chat_output

    # eight instant sources fill lite's source budget, but a quick answer is not "stopped at the tier's limit"
    assert chat_output("a", "completed", "quick", seed(8), 8, False) == {"answer": "a", "path": "quick"}
    assert chat_output("a", "completed", "research", seed(8), 8, False) == {
        "answer": "a", "path": "research", "limit_reached": True}
    assert chat_output("a", "completed", None, seed(1), 8, False) == {"answer": "a"}


def test_context_sources_and_passages():
    text = ("Intro sentence about the company. " * 40 + "Payment terms: Net 30 days from invoice date. "
            + "Closing remarks about nothing. " * 40)
    srcs = seed(5)
    out = fastpath.context_sources(srcs, {"c:doc1": text, "c:doc5": text}, "What are the payment terms?")
    assert "Net 30 days" in out[0]["excerpt"] and len(out[0]["excerpt"]) < len(text)
    assert out[4]["excerpt"] == "excerpt 5"  # beyond CONTEXT_DOCS: the search excerpt
    assert out[1]["excerpt"] == "excerpt 2"  # no stored text read (not readable now): the search excerpt
    assert fastpath.passages("Short doc. Two sentences.", "q") == "Short doc. Two sentences."
    assert fastpath.seed_message("q?", []) == "q?"
    long = [{**seed(1)[0], "excerpt": "word " * 200}]
    msg = fastpath.seed_message("q?", long)
    assert "[S1] Doc 1" in msg and "…" in msg and len(msg) < 600  # the loop re-sends it every step: kept short


async def test_instant_search_numbers_sources_and_never_raises():
    from agentsearch.types import SearchResponse, SearchResult

    async def search(p, req):
        assert req.mode == "fast" and req.max_results == fastpath.QUICK_SOURCES and req.queries == []
        return SearchResponse(results=[SearchResult(doc_id=f"d{i}", doc_version=1, chunk_ids=[f"d{i}#1#0"],
                                                    title=f"T{i}", excerpt="e", score=1.0) for i in range(3)],
                              mode="fast", timings_ms={"total": 12.0}, stats={"acl_dropped": 1},
                              index_generation="g")

    inst = await fastpath.instant_search(object(), "  payment   terms ", None, 2, search=search)
    assert [s["sid"] for s in inst.sources] == ["S1", "S2"] and inst.timings_ms == {"total": 12.0}  # tier cap

    async def boom(p, req):
        raise ConnectionError("opensearch down")

    bad = await fastpath.instant_search(object(), "q", None, 8, search=boom)
    assert bad.sources == [] and bad.error == "ConnectionError"


async def test_instant_events_order(monkeypatch):
    """The run log starts with: queued, routing, the step-0 search call, its sources, its result, progress."""
    from agentsearch import runlog
    from agentsearch.api.routers import chat

    got = []

    async def append(run_id, type_, data):
        got.append((type_, data))
        return len(got)

    monkeypatch.setattr(runlog, "append", append)
    inst = fastpath.Instant(seed(2), {"total": 9.0}, {}, "g", 15.0)
    await chat._instant_events("r1", "payment terms", fastpath.Route("quick", "lookup"), inst)
    assert [t for t, _ in got] == ["state", "state", "tool_call", "source", "source", "tool_result", "progress"]
    assert got[1][1] == {"state": "routing", "path": "quick", "reason": "lookup"}
    assert got[3][1]["sid"] == "S1" and set(got[3][1]) == set(fastpath.SOURCE_KEYS)
    assert got[5][1]["instant"] is True and got[5][1]["sids"] == ["S1", "S2"]
    assert got[6][1]["sources_read"] == 2


def test_timing_breakdown_reports_first_source_and_token():
    from datetime import UTC, datetime, timedelta

    from agentsearch import timing
    from agentsearch.types import RunEvent

    t0 = datetime(2026, 12, 16, tzinfo=UTC)
    at = lambda ms: t0 + timedelta(milliseconds=ms)
    evs = [RunEvent(seq=1, type="state", data={"state": "queued"}, ts=at(5)),
           RunEvent(seq=2, type="state", data={"state": "routing", "path": "quick"}, ts=at(6)),
           RunEvent(seq=3, type="source", data={"sid": "S1"}, ts=at(7)),
           RunEvent(seq=4, type="tool_result", data={"name": "search", "instant": True, "duration_ms": 40,
                                                     "sids": ["S1"]}, ts=at(8)),
           RunEvent(seq=5, type="delta", data={"text": "", "channel": "answer"}, ts=at(500)),
           RunEvent(seq=6, type="delta", data={"text": "Net", "channel": "answer"}, ts=at(700)),
           RunEvent(seq=7, type="final", data={"status": "completed", "timing": {"llm_calls": []}}, ts=at(900))]
    b = timing.breakdown(evs, t0)
    assert (b["path"], b["ttfs_ms"], b["ttft_ms"], b["instant_search_ms"]) == ("quick", 7.0, 700.0, 40.0)
    assert b["phases"]["search_ms"] == 0.0  # the instant search is outside total_ms
