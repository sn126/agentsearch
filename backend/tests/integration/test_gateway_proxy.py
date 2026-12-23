"""Gateway /v1/messages driven by the real anthropic SDK against the in-process app (fake provider)."""
import json
import uuid
from decimal import Decimal

import anthropic
import httpx2
import jsonschema
import pytest

from agentsearch.config import settings
from agentsearch.llm import budget, client
from agentsearch.llm.gateway import create_app
from agentsearch.llm.pricing import cost_usd
from agentsearch.llm.providers import FakeProvider

pytestmark = pytest.mark.integration


@pytest.fixture
async def env(tenant_factory):
    import httpx
    app = create_app(FakeProvider())
    client._transport = httpx.ASGITransport(app=app)
    t = await tenant_factory()
    r = await client.reserve(uuid.uuid4(), t["tenant_id"], t["user_id"], "core")

    def sdk(rid=None, token=None):
        return anthropic.AsyncAnthropic(
            base_url="http://gw", api_key=token or settings().gateway_internal_token,
            default_headers={"x-as-reservation": rid or r.id}, max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)))

    yield {"app": app, "t": t, "r": r, "sdk": sdk}
    client._transport = None


async def spent(r):
    return Decimal(str((await client.get_reservation(r.id))["spent_usd"]))


M = dict(model="claude-opus-5-5", max_tokens=512)


async def test_non_streaming_text_and_metering(env):
    msg = await env["sdk"]().messages.create(**M, messages=[{"role": "user", "content": "hello"}])
    assert msg.content[0].text.count("[S") == 2 and msg.stop_reason == "end_turn"
    assert await spent(env["r"]) == cost_usd("claude-opus-5-5", msg.usage.model_dump()) > 0


async def test_streaming_text_and_metering(env):
    sdk = env["sdk"]()
    async with sdk.messages.stream(**M, messages=[{"role": "user", "content": "hello"}]) as s:
        text = "".join([x async for x in s.text_stream])
        final = await s.get_final_message()
    assert "[S1]" in text and final.stop_reason == "end_turn"
    assert final.usage.output_tokens > 1
    assert await spent(env["r"]) == cost_usd("claude-opus-5-5", final.usage.model_dump())


async def test_tool_use_stream_and_nonstream(env):
    tools = [{"name": "search", "description": "s", "input_schema": {"type": "object"}}]
    msgs = [{"role": "user", "content": "quarterly revenue"}]
    m = await env["sdk"]().messages.create(**M, tools=tools, messages=msgs)
    assert m.stop_reason == "tool_use" and m.content[0].input == {"objective": "quarterly revenue", "queries": []}
    async with env["sdk"]().messages.stream(**M, tools=tools, messages=msgs) as s:
        final = await s.get_final_message()
    assert final.content[0].type == "tool_use" and final.content[0].input == m.content[0].input
    # after the tool result, a text answer
    msgs += [{"role": "assistant", "content": [b.model_dump() for b in m.content]},
             {"role": "user", "content": [{"type": "tool_result", "tool_use_id": m.content[0].id, "content": "r"}]}]
    m2 = await env["sdk"]().messages.create(**M, tools=tools, messages=msgs)
    assert m2.stop_reason == "end_turn"


async def test_structured_output(env):
    schema = {"type": "object", "additionalProperties": False, "required": ["output", "basis"], "properties": {
        "output": {"type": "object", "required": ["revenue", "note"], "properties": {
            "revenue": {"type": "number"}, "note": {"type": "string"}}},
        "basis": {"type": "array", "items": {"type": "object", "required": ["field", "citations", "reasoning",
                  "confidence"], "properties": {"field": {"type": "string"}, "citations": {"type": "array",
                  "items": {"type": "string"}}, "reasoning": {"type": "string"},
                  "confidence": {"enum": ["high", "medium", "low"]}}}}}}
    body = dict(**M, messages=[{"role": "user", "content": "go"}],
                extra_body={"output_config": {"format": {"type": "json_schema", "schema": schema}}})
    m = await env["sdk"]().messages.create(**body)
    out = json.loads(m.content[0].text)
    jsonschema.validate(out, schema)
    assert [b["field"] for b in out["basis"]] == ["revenue", "note"]
    assert [b["confidence"] for b in out["basis"]] == ["high", "low"]
    async with env["sdk"]().messages.stream(**body) as s:
        final = await s.get_final_message()
    assert json.loads(final.content[0].text) == out


async def test_402_when_reservation_spent(env):
    rid = env["r"].id
    await budget.add_spend(rid, env["t"]["tenant_id"], Decimal("1.0"))
    with pytest.raises(anthropic.APIStatusError) as e:
        await env["sdk"]().messages.create(**M, messages=[{"role": "user", "content": "x"}])
    assert e.value.status_code == 402
    assert e.value.body["error"]["type"] == "budget_exhausted"
    with pytest.raises(anthropic.APIStatusError) as e:
        async with env["sdk"]().messages.stream(**M, messages=[{"role": "user", "content": "x"}]) as s:
            await s.get_final_message()
    assert e.value.status_code == 402


async def test_auth_and_reservation_header(env):
    with pytest.raises(anthropic.AuthenticationError):
        await env["sdk"](token="nope").messages.create(**M, messages=[{"role": "user", "content": "x"}])
    with pytest.raises(anthropic.NotFoundError):
        await env["sdk"](rid=str(uuid.uuid4())).messages.create(**M, messages=[{"role": "user", "content": "x"}])
    with pytest.raises(anthropic.BadRequestError):
        c = anthropic.AsyncAnthropic(base_url="http://gw", api_key=settings().gateway_internal_token, max_retries=0,
                                     http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env["app"])))
        await c.messages.create(**M, messages=[{"role": "user", "content": "x"}])


async def test_closed_reservation_rejected_and_settle_flow(env):
    await env["sdk"]().messages.create(**M, messages=[{"role": "user", "content": "x"}])
    spent_before = await spent(env["r"])
    await client.settle(env["r"].id, "success")
    with pytest.raises(anthropic.APIStatusError) as e:
        await env["sdk"]().messages.create(**M, messages=[{"role": "user", "content": "x"}])
    assert e.value.status_code == 409
    assert await spent(env["r"]) == spent_before


async def test_unpriced_model_is_metered_in_tokens_and_capped(env):
    """A private model without a price costs $0, is recorded in llm_usage by tokens, and the tier's run token cap
    (TierSpec.max_run_tokens) bounds the run instead of dollars."""
    from agentsearch import db
    from agentsearch.llm import routing
    from agentsearch.llm.tiers import TIERS

    vllm = {"provider": "openai_compat", "base_url": "http://vllm.internal/v1", "local": True}
    routing.use(routing.build({"endpoints": {"vllm": vllm}, "models": {"open-32b": {"endpoint": "vllm"}}},
                              measured={}))
    try:
        rid, tid = env["r"].id, env["t"]["tenant_id"]
        msg = await env["sdk"]().messages.create(model="open-32b", max_tokens=512,
                                                 messages=[{"role": "user", "content": "hello"}])
        assert await spent(env["r"]) == 0
        n = await budget.tokens_spent(rid, tid)
        assert n == msg.usage.input_tokens + msg.usage.output_tokens > 0
        async with db.tenant_conn(tid) as conn:
            row = await (await conn.execute("SELECT model, cost_usd FROM llm_usage WHERE reservation_id = %s",
                                            (rid,))).fetchone()
        assert row["model"] == "open-32b" and row["cost_usd"] == 0
        # exhaust the core tier's token cap: the next call is refused with 402
        await budget.add_spend(rid, tid, Decimal(0), "open-32b", TIERS["core"].max_run_tokens, 0)
        with pytest.raises(anthropic.APIStatusError) as e:
            await env["sdk"]().messages.create(model="open-32b", max_tokens=512,
                                               messages=[{"role": "user", "content": "x"}])
        assert e.value.status_code == 402
        # local_models_only: a non-local model is refused at the gateway (403), an unknown model with 400
        routing.use(routing.build({"endpoints": {"vllm": vllm}, "models": {"open-32b": {"endpoint": "vllm"}}},
                                  local_models_only=True, measured={}))
        with pytest.raises(anthropic.APIStatusError) as e:
            await env["sdk"]().messages.create(**M, messages=[{"role": "user", "content": "x"}])
        assert e.value.status_code == 403 and e.value.body["error"]["type"] == "permission_error"
        with pytest.raises(anthropic.APIStatusError) as e:
            await env["sdk"]().messages.create(model="nope", max_tokens=5, messages=[{"role": "user", "content": "x"}])
        assert e.value.status_code == 400
    finally:
        routing.use(None)
