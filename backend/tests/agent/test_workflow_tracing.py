"""Per-call LLM timing reaches finalize, and every activity of a run gets a span when tracing is on."""
from agentsearch import tracing
from agentsearch.workflows.chat import ChatTurnWorkflow

from .test_workflows import MOCK, W, acts, chat_inp
from .test_workflows import llm_step as fake_llm_step


@MOCK.defn("agent_llm_step_timed")
async def timed_llm_step(p):
    r = await fake_llm_step(p)
    return {**r, "timing": {"step": p["step"], "ms": 5.0, "stop_reason": r["stop_reason"]}}


async def _run_chat():
    W.reset()
    return await ChatTurnWorkflow(acts={**acts(), "agent_llm_step": timed_llm_step}).run(chat_inp())


async def test_llm_call_timings_reach_finalize():
    tracing.shutdown()
    r = await _run_chat()
    assert r["status"] == "completed"
    assert W.finalized[0]["llm_calls"] == [{"step": 1, "ms": 5.0, "stop_reason": "tool_use"},
                                           {"step": 2, "ms": 5.0, "stop_reason": "end_turn"}]


async def test_tracing_spans_activities():
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exp = InMemorySpanExporter()
    tracing.setup("test", exporter=exp)
    try:
        with tracing.span("client"):
            r = await _run_chat()
        assert r["status"] == "completed"
        spans = exp.get_finished_spans()
        names = {s.name for s in spans}
        assert {"RunActivity:agent_start_run", "RunActivity:agent_llm_step", "RunActivity:agent_tool_call",
                "RunActivity:agent_finalize"} <= names
        client = next(s for s in spans if s.name == "client")
        assert all(s.context.trace_id == client.context.trace_id for s in spans)  # one trace per run
    finally:
        tracing.shutdown()
