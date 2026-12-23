"""llm step: real anthropic SDK against a mock transport replaying the fake provider's SSE stream."""
import json

import anthropic
import httpx2
import pytest

from agentsearch.agent import loop
from agentsearch.agent.basis import wrapper_schema
from agentsearch.agent.tools import tool_defs
from agentsearch.llm.providers import FakeProvider


class Gateway:
    def __init__(self, status=200):
        self.requests, self.status = [], status

    def client(self, rid):
        async def handler(req: httpx2.Request) -> httpx2.Response:
            body = json.loads(req.content)
            self.requests.append((dict(req.headers), body))
            if self.status != 200:
                return httpx2.Response(self.status, json={"type": "error", "error": {
                    "type": "budget_exhausted", "message": "no"}})
            fp = FakeProvider()
            msg = fp._message(body)
            chunks = [f"event: {n}\ndata: {json.dumps(d)}\n\n" async for n, d in fp._events(msg)]
            return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                                   content="".join(chunks).encode())

        return anthropic.AsyncAnthropic(base_url="http://gw", api_key="k", max_retries=0,
                                        default_headers={"x-as-reservation": rid},
                                        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))


def _events():
    ev = []

    async def emit(run_id, t, d):
        ev.append((t, d))
        return len(ev)
    return ev, emit


BASE = {"run_id": "r", "reservation_id": "res-1", "tier": "lite", "step": 1}


async def _no_workspace(p):
    return ""


async def test_tool_use_step_and_request_shape():
    gw, (_ev, emit) = Gateway(), _events()
    out = await loop.run_step({**BASE, "system": "sys", "tools": tool_defs(),
                               "messages": [{"role": "user", "content": "quarterly revenue?"}]},
                              client_factory=gw.client, emit=emit, workspace=_no_workspace)
    assert out["stop_reason"] == "tool_use"
    tu = out["content"][0]
    assert tu == {"type": "tool_use", "id": tu["id"], "name": "search",
                  "input": {"objective": "quarterly revenue?", "queries": []}}
    headers, body = gw.requests[0]
    assert headers["x-as-reservation"] == "res-1" and "server-side-fallback-2026-07-01" in headers["anthropic-beta"]
    assert body["fallbacks"] == "default" and body["output_config"] == {"effort": "low"}
    assert body["stream"] is True and "thinking" not in body and "tool_choice" not in body
    assert all(t["eager_input_streaming"] for t in body["tools"])
    json.dumps(out)  # plain JSON for Temporal


async def test_text_step_streams_deltas():
    gw, (ev, emit) = Gateway(), _events()
    msgs = [{"role": "user", "content": "q"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "search", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "[S1] x"}]}]
    out = await loop.run_step({**BASE, "step": 2, "messages": msgs, "tools": tool_defs()},
                              client_factory=gw.client, emit=emit)
    assert out["stop_reason"] == "end_turn" and "[S1]" in out["text"]
    deltas = [d for t, d in ev if t == "delta"]
    assert "".join(d["text"] for d in deltas) == out["text"] and all(d["step"] == 2 for d in deltas)
    assert out["cost_usd"] > 0 and out["usage"]["output_tokens"] > 0


async def test_structured_output_parsed_and_validated():
    gw, (_ev, emit) = Gateway(), _events()
    schema = wrapper_schema({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]})
    out = await loop.run_step({**BASE, "messages": [{"role": "user", "content": "q"}], "output_schema": schema,
                               "channel": "output"}, client_factory=gw.client, emit=emit)
    assert out["valid"] and set(out["parsed"]) == {"output", "basis"}
    assert gw.requests[0][1]["output_config"]["format"] == {"type": "json_schema", "schema": schema}


async def test_402_maps_to_run_limit_reached():
    """A 402 from /v1/messages means this run's reservation (the tier's per-run limit) is spent, not the workspace
    budget: it gets its own code and message (evals: lite runs were reported as "workspace budget used up")."""
    gw, (_ev, emit) = Gateway(status=402), _events()
    with pytest.raises(loop.LLMStepError) as e:
        await loop.run_step({**BASE, "messages": [{"role": "user", "content": "q"}]},
                            client_factory=gw.client, emit=emit)
    assert e.value.code == "run_limit_reached" and not e.value.retryable
    from agentsearch import runerrors
    assert runerrors.known("run_limit_reached")
    msg = runerrors.message_for("run_limit_reached")
    assert "tier" in msg and msg != runerrors.message_for("budget_exhausted")


def test_price_and_block_json():
    assert loop.price({"input_tokens": 1_000_000, "output_tokens": 1_000_000}) == pytest.approx(24.0)
    assert loop.block_to_json({"type": "thinking", "thinking": "", "signature": "s", "x": 1}) == {
        "type": "thinking", "thinking": "", "signature": "s"}


async def test_malformed_eager_tool_json_reissued_with_buffered_tool_input():
    """Sonnet 5.5 sometimes streams malformed tool JSON under eager input streaming; the SDK raises mid-stream. The
    re-issue must be a different request (buffered tool input, validated by the server), not the same one again."""
    from agentsearch.llm.providers import MALFORMED_TOOL_JSON

    gw, (ev, emit) = Gateway(), _events()
    out = await loop.run_step({**BASE, "system": "sys", "tools": tool_defs(),
                               "messages": [{"role": "user", "content": f"q {MALFORMED_TOOL_JSON}"}]},
                              client_factory=gw.client, emit=emit, workspace=_no_workspace)
    assert out["stop_reason"] == "tool_use" and out["timing"]["attempts"] == 2
    assert out["content"][0]["input"]["objective"] == f"q {MALFORMED_TOOL_JSON}"
    first, second = (body["tools"] for _h, body in gw.requests)
    assert all(t["eager_input_streaming"] for t in first)
    assert not any("eager_input_streaming" in t for t in second)
    assert [t["name"] for t in second] == [t["name"] for t in first]
    assert ("state", {"state": "step_retry", "step": 1, "reason": "invalid_tool_json"}) in ev


async def test_malformed_tool_json_every_attempt_is_invalid_tool_json(monkeypatch):
    from agentsearch.llm.providers import MALFORMED_TOOL_JSON

    monkeypatch.setattr(loop, "buffered_tools", lambda tools: tools)  # the server never buffers: always malformed
    gw, (_ev, emit) = Gateway(), _events()
    with pytest.raises(loop.LLMStepError) as e:
        await loop.run_step({**BASE, "tools": tool_defs(),
                             "messages": [{"role": "user", "content": MALFORMED_TOOL_JSON}]},
                            client_factory=gw.client, emit=emit)
    assert e.value.code == "invalid_tool_json" and not e.value.retryable and len(gw.requests) == 3
