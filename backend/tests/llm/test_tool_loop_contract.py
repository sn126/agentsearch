"""Tool-loop contract: the agent's real LLM step (agent/loop.run_step: anthropic SDK, streaming, eager tool input)
over a provider adapter, provider-neutral. Every provider must:

  plan     answer the first turn with valid calls to the agent's own tools (inputs validate), stop_reason tool_use
  loop     take the tool results back (one user message, all results) and reach end_turn with a cited answer
           within the read budget
  extract  return schema-valid structured output (the research final call's wrapper schema)
  answer   answer without tools (the stage that finishes a run that hit its limits)

Providers:
  fake      FakeProvider (CI, deterministic)
  replay    the openai_compat adapter over recorded Ollama qwen3.8:27b responses (CI, offline): exercises the
            Chat Completions translation and the SDK's parsing of the translated stream
  ollama    live: the openai_compat adapter against http://localhost:11434/v1 (marker live_openai_compat;
            `pytest --live-openai-compat -m live_openai_compat tests/llm`). AS_RECORD_FIXTURES=1 re-records the
            replay fixture from this run.
"""
import json
import os

import anthropic
import httpx2
import pytest
from model_fixtures import FIXTURES, RecordingTransport, contract_key, load, replay_transport
from pydantic import ValidationError

from agentsearch.agent import loop, prompts
from agentsearch.agent.basis import wrapper_schema
from agentsearch.agent.tools import (
    ExtractInput,
    ListInput,
    SearchInput,
    format_listing,
    format_tool_result,
    tool_defs,
)
from agentsearch.llm.base import CallContext
from agentsearch.llm.capabilities import KNOWN_MODELS, ModelSpec
from agentsearch.llm.openai_compat import OpenAICompatProvider
from agentsearch.llm.providers import FakeProvider
from agentsearch.llm.routing import Endpoint

OLLAMA_URL = os.environ.get("AS_TEST_OLLAMA_URL", "http://localhost:11434/v1")
OLLAMA_MODEL = os.environ.get("AS_TEST_OLLAMA_MODEL", "qwen3.8:27b")
CONTRACT_FIXTURE = "qwen3.8-27b.ollama.contract.json"
QUESTION = "What is our refund policy for enterprise customers? How many days do they have?"
FACT = "Enterprise customers may request a full refund within 45 days of the invoice date."
MAX_READS = 4
VALIDATORS = {"search": SearchInput, "extract": ExtractInput, "list_documents": ListInput}
EXTRACT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["refund_days", "applies_to"],
                  "properties": {"refund_days": {"type": "integer"}, "applies_to": {"type": "string"}}}


def qwen_spec() -> ModelSpec:
    return ModelSpec(name=OLLAMA_MODEL, endpoint="ollama", model_class="open", params_b=27.8, context_tokens=262_144,
                     max_output_tokens=8192, structured_output="grammar", effort=False, server_fallbacks=False,
                     thinking="none", price=None, tier="T2")


OLLAMA = Endpoint("ollama", "openai_compat", base_url=OLLAMA_URL, auth="none", local=True)


class Harness:
    """A stand-in for the gateway in front of one provider: the SDK talks to it over a mock transport."""

    def __init__(self, kind: str):
        self.kind = kind
        self.semantic = kind != "fake"  # real models must also *use* the tool result
        self.recorder = None
        if kind == "fake":
            self.provider, self.spec, self.endpoint = FakeProvider(), KNOWN_MODELS["claude-opus-5-5"], None
        else:
            if kind == "replay":
                transport = replay_transport(load(CONTRACT_FIXTURE), contract_key)
            elif os.environ.get("AS_RECORD_FIXTURES") == "1":
                transport = self.recorder = RecordingTransport(contract_key)
            else:
                transport = None
            self.provider = OpenAICompatProvider(OLLAMA, transport=transport)
            self.spec, self.endpoint = qwen_spec(), OLLAMA
        self.requests: list[dict] = []

    def client(self, rid: str):
        async def handler(req: httpx2.Request) -> httpx2.Response:
            body = json.loads(req.content)
            self.requests.append(body)
            ctx = CallContext(tier="base", spec=self.spec, endpoint=self.endpoint)
            events = await self.provider.stream(body, ctx)
            chunks = [f"event: {n}\ndata: {json.dumps(d)}\n\n" async for n, d in events]
            return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                                   content="".join(chunks).encode())

        return anthropic.AsyncAnthropic(base_url="http://gw", api_key="k", max_retries=0,
                                        default_headers={"x-as-reservation": rid},
                                        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler),
                                                                       timeout=600))

    async def step(self, **p):
        async def emit(*_a):
            return 0

        async def no_ws(_p):
            return ""

        base = {"run_id": "r-contract", "reservation_id": "res-contract", "tier": "base", "step": 1,
                "model": self.spec.name}
        return await loop.run_step({**base, **p}, client_factory=self.client, emit=emit, workspace=no_ws)

    def save(self):
        if self.recorder is not None:
            self.recorder.save(FIXTURES / CONTRACT_FIXTURE, OLLAMA_MODEL,
                               f"recorded live from Ollama {OLLAMA_MODEL} (OpenAI-compatible endpoint) by "
                               "tests/llm/test_tool_loop_contract.py with AS_RECORD_FIXTURES=1")


def run_tool(tu: dict) -> dict:
    """Canned tool execution with the real result formats."""
    entry = {"sid": "S1", "doc_id": "doc-refunds", "title": "Refund policy (enterprise)", "excerpt": FACT}
    if tu["name"] == "list_documents":
        content = format_listing([{**entry, "listed": True, "modified": "2026-11-02"}], 1)
    else:
        content = format_tool_result([entry])
    return {"type": "tool_result", "tool_use_id": tu["id"], "content": content}


def check_tool_uses(out: dict) -> list[dict]:
    assert out["stop_reason"] == "tool_use", out
    tus = [b for b in out["content"] if b["type"] == "tool_use"]
    assert tus, out["content"]
    for tu in tus:
        assert tu["id"] and tu["name"] in VALIDATORS, tu
        try:
            VALIDATORS[tu["name"]].model_validate(tu["input"])
        except ValidationError as e:
            pytest.fail(f"invalid {tu['name']} input {tu['input']}: {e}")
    return tus


async def contract(h: Harness) -> dict:
    tools = tool_defs(eager_input_streaming=True)
    messages = [{"role": "user", "content": QUESTION}]
    # plan
    out = await h.step(system=prompts.CHAT_SYSTEM, messages=messages, tools=tools)
    json.dumps(out)
    assert out["usage"].get("input_tokens", 0) > 0 and out["usage"].get("output_tokens", 0) > 0
    tus = check_tool_uses(out)
    # loop: results back, until an answer
    answer = None
    for i in range(MAX_READS):
        messages += [{"role": "assistant", "content": out["content"]},
                     {"role": "user", "content": [run_tool(t) for t in tus]}]
        out = await h.step(system=prompts.CHAT_SYSTEM, messages=messages, tools=tools, step=2 + i)
        if out["stop_reason"] == "end_turn":
            answer = out["text"]
            break
        tus = check_tool_uses(out)
    assert answer, f"no end_turn within {MAX_READS} reads"
    assert "[S1]" in answer, answer
    if h.semantic:
        assert "45" in answer, answer
    # extract: schema-valid structured output (the research final call's shape)
    schema = wrapper_schema(EXTRACT_SCHEMA)
    ex = await h.step(system=prompts.RESEARCH_SYSTEM, output_schema=schema, max_tokens=4000, channel="output",
                      messages=[{"role": "user", "content": f"{QUESTION}\n\nSource [S1]: {FACT}\n\nFill the schema; "
                                                            "cite [S1] in the basis."}])
    assert ex["valid"], ex.get("invalid_reason") or ex["text"]
    if h.semantic:
        assert ex["parsed"]["output"]["refund_days"] == 45
    # answer: no tools
    fin = await h.step(system=prompts.CHAT_SYSTEM, messages=[{"role": "user", "content": prompts.final_chat_message(
        QUESTION, [{"sid": "S1", "title": "Refund policy (enterprise)", "doc_id": "doc-refunds", "excerpt": FACT}])}])
    assert fin["stop_reason"] == "end_turn" and fin["text"].strip()
    return {"answer": answer, "extract": ex["parsed"], "final": fin["text"], "calls": len(h.requests)}


@pytest.mark.parametrize("kind", ["fake", "replay"])
async def test_tool_loop_contract(kind):
    await contract(Harness(kind))


@pytest.mark.live_openai_compat
async def test_tool_loop_contract_live_ollama():
    h = Harness("ollama")
    res = await contract(h)
    h.save()
    print(json.dumps(res, indent=1))
