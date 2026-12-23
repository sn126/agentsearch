"""No-DB tests: pricing, schema generator, fake provider shapes, AnthropicProvider against a mocked upstream."""
import json
from decimal import Decimal

import anthropic
import httpx2
import jsonschema
import pytest

from agentsearch.llm import pricing
from agentsearch.llm.providers import (
    AnthropicProvider,
    CallContext,
    FakeProvider,
    ProviderError,
    prepare_body,
)
from agentsearch.llm.schemagen import generate, generate_structured, leaf_paths

CTX = CallContext(tier="lite")


def test_pricing():
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000}
    assert pricing.cost_usd("claude-opus-5-5", u) == Decimal("24.200000")
    assert pricing.cost_usd("claude-sonnet-5-5", u) == Decimal("12.100000")
    assert pricing.cost_usd("claude-haiku-5-5", {"input_tokens": 1_000_000}) == Decimal("0.100000")
    # a model without a configured price is unpriced (token budgets bound it), not "Opus price"
    assert pricing.cost_usd("mystery", {"output_tokens": 1_000_000}) == Decimal("0")
    # ... unless it answered for a priced model it was asked for (server-side fallback to an unlisted id)
    assert pricing.cost_usd("mystery", {"output_tokens": 1_000_000}, "claude-opus-5-5") == Decimal("20.000000")
    # an unlisted Claude id is priced as its family's current model
    assert pricing.cost_usd("claude-opus-5-5-20270101", {"cache_creation_input_tokens": 1_000_000}) == Decimal(
        "5.000000")
    assert pricing.cost_usd("claude-opus-4-8", {"output_tokens": 1_000_000}) == Decimal("25.000000")


SCHEMAS = [
    {"type": "object", "properties": {"a": {"type": "string"}, "n": {"type": "integer", "minimum": 5},
     "x": {"type": "number", "maximum": 0.5, "minimum": -1}, "b": {"type": "boolean"},
     "e": {"enum": ["p", "q"]}, "l": {"type": "array", "items": {"type": "string"}, "minItems": 2},
     "o": {"type": "object", "properties": {"z": {"type": "string", "maxLength": 4}}, "required": ["z"],
           "additionalProperties": False}}, "required": ["a", "n"], "additionalProperties": False},
    {"type": "array", "items": {"$ref": "#/$defs/I"}, "$defs": {"I": {"type": "object",
     "properties": {"k": {"type": ["string", "null"]}}, "required": ["k"]}}},
    {"anyOf": [{"type": "null"}, {"type": "integer"}]},
    {"type": "string", "minLength": 50},
]


@pytest.mark.parametrize("schema", SCHEMAS)
def test_schemagen_valid(schema):
    jsonschema.validate(generate(schema), schema)


def _wrapper(user_schema):
    return {"type": "object", "additionalProperties": False, "required": ["output", "basis"], "properties": {
        "output": user_schema,
        "basis": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                  "required": ["field", "citations", "reasoning", "confidence"], "properties": {
                      "field": {"type": "string"}, "citations": {"type": "array", "items": {"type": "string"}},
                      "reasoning": {"type": "string"}, "confidence": {"enum": ["high", "medium", "low"]}}}}}}


def test_wrapper_basis():
    user = {"type": "object", "properties": {"name": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}, "minItems": 2}}, "required": ["name"]}
    w = _wrapper(user)
    out = generate_structured(w)
    jsonschema.validate(out, w)
    assert [b["field"] for b in out["basis"]] == ["name", "tags.0", "tags.1"]
    assert [b["confidence"] for b in out["basis"]] == ["high", "low", "low"]
    assert all(b["citations"] == ["S1", "S2"] for b in out["basis"])
    assert generate_structured(w) == out  # deterministic
    assert leaf_paths({"a": {"b": [1, {"c": 2}]}}) == ["a.b.0", "a.b.1.c"]


async def collect(it):
    return [e async for e in it]


async def test_fake_text_and_stream_consistent():
    body = {"model": "claude-opus-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
    f = FakeProvider()
    msg = await f.create(body, CTX)
    assert msg == await f.create(body, CTX)
    assert "[S1]" in msg["content"][0]["text"] and "[S2]" in msg["content"][0]["text"]
    evs = await collect(await f.stream(body, CTX))
    names = [n for n, _ in evs]
    assert names[0] == "message_start" and names[-2:] == ["message_delta", "message_stop"]
    assert "content_block_start" in names and "content_block_stop" in names
    text = "".join(d["delta"]["text"] for n, d in evs if n == "content_block_delta")
    assert text == msg["content"][0]["text"]
    assert evs[-2][1]["usage"]["output_tokens"] == msg["usage"]["output_tokens"]


async def test_fake_tool_use_then_text():
    tools = [{"name": "search", "description": "d", "input_schema": {"type": "object"}}]
    body = {"model": "m", "max_tokens": 10, "tools": tools, "messages": [{"role": "user", "content": "find x"}]}
    msg = await FakeProvider().create(body, CTX)
    assert msg["stop_reason"] == "tool_use"
    assert msg["content"][0]["input"] == {"objective": "find x", "queries": []}
    body["messages"] += [{"role": "assistant", "content": msg["content"]},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id":
                                                       msg["content"][0]["id"], "content": "ok"}]}]
    msg2 = await FakeProvider().create(body, CTX)
    assert msg2["stop_reason"] == "end_turn" and msg2["content"][0]["type"] == "text"


def test_prepare_body_rules():
    b = prepare_body({"messages": [], "thinking": {"type": "disabled"},
                      "tool_choice": {"type": "any"}, "betas": ["x"]}, CallContext(tier="core"))
    assert "thinking" not in b and "tool_choice" not in b and "betas" not in b
    assert b["model"] == "claude-opus-5-5" and b["output_config"] == {"effort": "high"}
    assert b["fallbacks"] == "default"
    b = prepare_body({"output_config": {"effort": "low", "format": {"type": "json_schema", "schema": {}}},
                      "tool_choice": {"type": "auto"}}, CallContext(tier="core"))
    assert b["output_config"]["effort"] == "low" and b["tool_choice"] == {"type": "auto"}


# ---- AnthropicProvider against a mocked upstream (the SDK is httpx2-based, so MockTransport, not respx)

def _provider(handler):
    c = anthropic.AsyncAnthropic(api_key="k", base_url="https://up.test", max_retries=0,
                                 http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
    return AnthropicProvider(c)


async def test_anthropic_provider_create_forwards():
    seen = {}

    def handler(req: httpx2.Request):
        seen["body"], seen["headers"], seen["url"] = json.loads(req.content), req.headers, str(req.url)
        return httpx2.Response(200, json={"id": "msg_1", "type": "message", "role": "assistant",
                                          "content": [{"type": "text", "text": "yo"}], "model": "claude-opus-5-5",
                                          "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 2}})

    p = _provider(handler)
    out = await p.create({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5,
                          "thinking": {"type": "disabled"}}, CallContext(tier="base", beta_header="foo-1"))
    assert out["content"][0]["text"] == "yo"
    assert seen["url"].startswith("https://up.test/v1/messages") and "beta=true" in seen["url"]
    h = seen["headers"]
    assert h.get("x-api-key") == "k" or "k" in h.get("authorization", "")
    assert set(seen["headers"]["anthropic-beta"].split(",")) == {"foo-1", "server-side-fallback-2026-07-01"}
    b = seen["body"]
    assert b["model"] == "claude-opus-5-5" and b["fallbacks"] == "default" and "thinking" not in b
    assert b["output_config"] == {"effort": "medium"} and "stream" not in b


SSE = (
    'event: message_start\ndata: {"type":"message_start","message":{"id":"m","model":"claude-opus-5-5",'
    '"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"a"}}\n\n'
    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}\n\n'
    'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


async def test_anthropic_provider_stream_and_errors():
    def handler(req):
        assert json.loads(req.content)["stream"] is True
        return httpx2.Response(200, content=SSE.encode(), headers={"content-type": "text/event-stream"})

    evs = await collect(await _provider(handler).stream({"messages": []}, CTX))
    assert [n for n, _ in evs] == ["message_start", "content_block_delta", "message_delta", "message_stop"]

    def bad(req):
        return httpx2.Response(429, json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}})

    with pytest.raises(ProviderError) as ei:
        await _provider(bad).create({"messages": []}, CTX)
    assert ei.value.status == 429 and ei.value.body["error"]["type"] == "rate_limit_error"
    with pytest.raises(ProviderError) as ei:
        await _provider(bad).stream({"messages": []}, CTX)
    assert ei.value.status == 429


def test_affordable_max_tokens_caps_output_to_remaining_budget():
    from decimal import Decimal

    from agentsearch.llm import pricing

    body = {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "x" * 4000}]}
    cap = pricing.affordable_max_tokens("claude-opus-5-5", Decimal("0.05"), body)
    # input ~1000 tokens at $4/MTok = $0.004; remaining $0.046 at $20/MTok = 2300 tokens
    assert 2250 <= cap <= 2310
    assert pricing.affordable_max_tokens("claude-opus-5-5", Decimal("0.001"), body) == 0


async def test_gateway_meters_a_stream_the_client_aborts():
    """The worker aborts a stream whose tool JSON does not parse; Starlette then cancels the response through an
    anyio cancel scope. The attempt must still be charged (c08 in eval 20261215T192316Z: 3 upstream calls, $0)."""
    import anyio
    import anyio.lowlevel

    from agentsearch.llm.gateway import UsageMeter, metered_sse

    closed, recorded = [], []

    async def upstream():
        try:
            yield "message_start", {"type": "message_start", "message": {
                "model": "claude-sonnet-5-5", "usage": {"input_tokens": 3000, "output_tokens": 1}}}
            await anyio.sleep(30)  # the rest of the stream never arrives: the client has gone
            yield "message_stop", {"type": "message_stop"}
        finally:
            closed.append(True)

    meter = UsageMeter("claude-sonnet-5-5")

    async def record():
        await anyio.lowlevel.checkpoint()  # an await inside the cancelled scope (the DB write)
        recorded.append(meter.tokens)

    got = []
    async with anyio.create_task_group() as tg:
        async def consume():
            async for chunk in metered_sse(upstream(), meter, record):
                got.append(chunk)
        tg.start_soon(consume)
        while not got:
            await anyio.sleep(0.01)
        tg.cancel_scope.cancel()  # what StreamingResponse does on http.disconnect
    assert closed == [True] and recorded == [(3000, 1)]
