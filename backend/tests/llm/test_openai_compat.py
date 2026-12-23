"""openai_compat adapter: Anthropic Messages <-> Chat Completions translation, streaming, errors, Azure shape."""
import json

import httpx
import pytest

from agentsearch.llm.base import CallContext, ProviderError
from agentsearch.llm.capabilities import ModelSpec
from agentsearch.llm.openai_compat import (
    OpenAICompatProvider,
    from_chat_response,
    to_chat_request,
    translate_stream,
)
from agentsearch.llm.routing import Endpoint

SPEC = ModelSpec(name="m-open", endpoint="vllm", upstream="org/m-open-32b", model_class="open", params_b=32,
                 structured_output="grammar", context_tokens=131072, max_output_tokens=8192, effort=False,
                 server_fallbacks=False, price=None, tier="T2")
EP = Endpoint("vllm", "openai_compat", base_url="http://vllm.test/v1", auth="none", local=True)
CTX = CallContext(tier="base", spec=SPEC, endpoint=EP)
TOOL = {"name": "search", "description": "Search", "input_schema": {"type": "object", "properties": {
    "objective": {"type": "string"}}, "required": ["objective"]}, "eager_input_streaming": True,
    "cache_control": {"type": "ephemeral"}}


def test_request_translation_full():
    body = {
        "model": "m-open", "max_tokens": 20000, "system": [{"type": "text", "text": "be brief"}],
        "thinking": {"type": "adaptive"}, "fallbacks": "default", "betas": ["x"],
        "output_config": {"effort": "low"},
        "tools": [TOOL, {"type": "web_search_20260318", "name": "web_search"}],
        "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
        "stop_sequences": ["END"],
        "messages": [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "", "signature": "s"},
                {"type": "text", "text": "looking"},
                {"type": "tool_use", "id": "t1", "name": "search", "input": {"objective": "a"}},
                {"type": "tool_use", "id": "t2", "name": "search", "input": {"objective": "b"}}]},
            {"role": "user", "content": [
                {"type": "text", "text": "and also"},
                {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "r1"}]},
                {"type": "tool_result", "tool_use_id": "t2", "content": "boom", "is_error": True}]},
            {"role": "system", "content": "mid-conversation note"},
        ],
    }
    r = to_chat_request(body, CTX)
    assert r["model"] == "org/m-open-32b"
    assert r["max_tokens"] == 8192  # clipped to the model's output cap
    assert [m["role"] for m in r["messages"]] == ["system", "user", "assistant", "tool", "tool", "user", "system"]
    asst = r["messages"][2]
    assert asst["content"] == "looking"
    assert [c["id"] for c in asst["tool_calls"]] == ["t1", "t2"]
    assert json.loads(asst["tool_calls"][0]["function"]["arguments"]) == {"objective": "a"}
    assert r["messages"][3] == {"role": "tool", "tool_call_id": "t1", "content": "r1"}
    assert r["messages"][4]["content"] == "Error: boom"
    assert r["messages"][5] == {"role": "user", "content": "and also"}
    assert [t["function"]["name"] for t in r["tools"]] == ["search"]  # server tool dropped
    assert "strict" not in r["tools"][0]["function"]
    assert r["tool_choice"] == "required" and r["parallel_tool_calls"] is False
    assert r["stop"] == ["END"]
    for k in ("thinking", "fallbacks", "betas", "output_config", "reasoning_effort", "stream"):
        assert k not in r


def test_request_structured_modes_and_effort():
    fmt = {"output_config": {"format": {"type": "json_schema", "schema": {"type": "object"}}, "effort": "high"}}
    body = {"model": "m-open", "messages": [{"role": "user", "content": "x"}], **fmt}
    r = to_chat_request(body, CTX)
    assert r["response_format"] == {"type": "json_schema", "json_schema": {
        "name": "output", "schema": {"type": "object"}, "strict": True}}
    jm = CallContext(spec=SPEC.with_(structured_output="json_mode", effort_param="reasoning_effort"), endpoint=EP)
    r = to_chat_request(body, jm)
    assert r["response_format"] == {"type": "json_object"} and r["reasoning_effort"] == "high"
    assert r["messages"][0]["role"] == "system" and '{"type": "object"}' in r["messages"][0]["content"]
    r = to_chat_request(body, CallContext(spec=SPEC.with_(structured_output="none"), endpoint=EP))
    assert "response_format" not in r and "JSON Schema" in r["messages"][0]["content"]
    r = to_chat_request({**body, "stream": True}, CTX)
    assert r["stream"] is True and r["stream_options"] == {"include_usage": True}
    r = to_chat_request({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "see"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}]}]}, CTX)
    assert r["messages"][0]["content"][1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}


def test_response_translation():
    resp = {"id": "c1", "model": "org/m-open-32b", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": "<think>hmm</think>\nCalling.", "reasoning": "internal",
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "search", "arguments": "{\"objective\": \"x\"}"}}]}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 60}}}
    m = from_chat_response(resp, "m-open")
    assert m["model"] == "m-open" and m["stop_reason"] == "tool_use" and m["type"] == "message"
    assert m["content"] == [{"type": "text", "text": "Calling."},
                            {"type": "tool_use", "id": "call_1", "name": "search", "input": {"objective": "x"}}]
    assert m["usage"] == {"input_tokens": 40, "output_tokens": 7, "cache_read_input_tokens": 60,
                          "cache_creation_input_tokens": 0}
    for fin, stop in (("stop", "end_turn"), ("length", "max_tokens"), ("content_filter", "refusal"),
                      (None, "end_turn")):
        r = from_chat_response({"choices": [{"finish_reason": fin, "message": {"content": "a"}}]}, "m")
        assert r["stop_reason"] == stop
    # Ollama reports finish_reason "stop" with tool calls: still tool_use
    r = from_chat_response({"choices": [{"finish_reason": "stop", "message": {"content": "", "tool_calls": [
        {"id": "c", "function": {"name": "search", "arguments": "not json"}}]}}]}, "m")
    assert r["stop_reason"] == "tool_use" and r["content"][0]["input"] == {}


async def _agen(xs):
    for x in xs:
        yield x


def _chunk(delta=None, finish=None, usage=None):
    c = {"id": "s1", "object": "chat.completion.chunk", "choices": [] if delta is None and finish is None else [
        {"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    if usage:
        c["usage"] = usage
    return c


async def test_stream_translation_text_then_tools():
    chunks = [
        _chunk({"role": "assistant", "content": "", "reasoning": "thinking..."}),
        _chunk({"content": "<thi"}), _chunk({"content": "nk>secret</think>Let me "}), _chunk({"content": "look."}),
        _chunk({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                "function": {"name": "search", "arguments": "{\"objec"}}]}),
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": "tive\": \"x\"}"}}]}),
        _chunk({"tool_calls": [{"index": 1, "id": "call_b", "function": {"name": "search",
                                                                          "arguments": "{\"objective\": \"y\"}"}}]}),
        _chunk(finish="tool_calls"),
        _chunk(usage={"prompt_tokens": 50, "completion_tokens": 9}),
    ]
    evs = [e async for e in translate_stream(_agen(chunks), "m-open")]
    names = [n for n, _ in evs]
    assert names[0] == "message_start" and names[-2:] == ["message_delta", "message_stop"]
    text = "".join(d["delta"]["text"] for n, d in evs if n == "content_block_delta"
                   and d["delta"]["type"] == "text_delta")
    assert text == "Let me look."
    starts = [d for n, d in evs if n == "content_block_start"]
    assert [s["content_block"]["type"] for s in starts] == ["text", "tool_use", "tool_use"]
    assert [s["index"] for s in starts] == [0, 1, 2]
    pj = "".join(d["delta"]["partial_json"] for n, d in evs if n == "content_block_delta" and d["index"] == 1)
    assert json.loads(pj) == {"objective": "x"}
    assert names.count("content_block_stop") == 3
    md = evs[-2][1]
    assert md["delta"]["stop_reason"] == "tool_use"
    assert md["usage"]["input_tokens"] == 50 and md["usage"]["output_tokens"] == 9


async def test_stream_parses_in_the_anthropic_sdk():
    """The translated stream, served as SSE, is accepted by the SDK's stream accumulator (what the loop uses)."""
    import anthropic
    import httpx2

    chunks = [_chunk({"content": "Hello "}), _chunk({"content": "[S1]."}), _chunk(finish="stop"),
              _chunk(usage={"prompt_tokens": 5, "completion_tokens": 3})]
    sse = "".join([f"event: {n}\ndata: {json.dumps(d)}\n\n" async for n, d in translate_stream(_agen(chunks), "m")])
    client = anthropic.AsyncAnthropic(api_key="k", base_url="http://gw", http_client=httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda r: httpx2.Response(200, content=sse.encode(), headers={
            "content-type": "text/event-stream"}))))
    async with client.messages.stream(model="m", max_tokens=10, messages=[{"role": "user", "content": "x"}]) as s:
        final = await s.get_final_message()
    assert final.content[0].text == "Hello [S1]." and final.stop_reason == "end_turn"
    assert final.usage.input_tokens == 5 and final.usage.output_tokens == 3


def _provider(handler, ep=EP):
    return OpenAICompatProvider(ep, transport=httpx.MockTransport(handler))


async def test_provider_create_stream_and_errors(monkeypatch):
    seen = {}

    def ok(req: httpx.Request):
        seen["url"], seen["headers"], seen["body"] = str(req.url), req.headers, json.loads(req.content)
        if seen["body"].get("stream"):
            lines = [f"data: {json.dumps(_chunk({'content': 'hi'}))}", "", f"data: {json.dumps(_chunk(finish='stop'))}",
                     "", "data: [DONE]", ""]
            return httpx.Response(200, content="\n".join(lines).encode(), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"id": "x", "choices": [{"finish_reason": "stop", "message": {
            "content": "hello"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1}})

    msg = await _provider(ok).create({"model": "m-open", "messages": [{"role": "user", "content": "q"}]}, CTX)
    assert msg["content"][0]["text"] == "hello" and seen["url"] == "http://vllm.test/v1/chat/completions"
    assert "authorization" not in seen["headers"]
    evs = [e async for e in await _provider(ok).stream({"model": "m-open", "messages": []}, CTX)]
    assert evs[0][0] == "message_start" and evs[-1][0] == "message_stop"

    def bad(req):
        return httpx.Response(429, json={"error": {"message": "slow down", "type": "rate_limit"}})

    with pytest.raises(ProviderError) as ei:
        await _provider(bad).create({"messages": []}, CTX)
    assert ei.value.status == 429 and ei.value.body["error"]["type"] == "rate_limit_error"
    with pytest.raises(ProviderError) as ei:
        await _provider(bad).stream({"messages": []}, CTX)
    assert ei.value.status == 429

    def down(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(ProviderError) as ei:
        await _provider(down).create({"messages": []}, CTX)
    assert ei.value.status == 502

    # Azure OpenAI: deployment URL, api-key header, api-version query; the key comes from the named env var
    monkeypatch.setenv("AZ_KEY", "secret-az")
    az = Endpoint("azure", "openai_compat", base_url="https://acme.openai.azure.com", auth="api-key",
                  api_key_env="AZ_KEY", api_version="2024-10-21")
    await _provider(ok, az).create({"messages": []}, CallContext(spec=SPEC.with_(upstream="gpt-prod"), endpoint=az))
    assert seen["url"] == "https://acme.openai.azure.com/openai/deployments/gpt-prod/chat/completions?api-version=2024-10-21"
    assert seen["headers"]["api-key"] == "secret-az" and "authorization" not in seen["headers"]
    bearer = Endpoint("gw", "openai_compat", base_url="https://gw.test/v1", api_key_env="AZ_KEY")
    await _provider(ok, bearer).create({"messages": []}, CallContext(spec=SPEC, endpoint=bearer))
    assert seen["headers"]["authorization"] == "Bearer secret-az"
