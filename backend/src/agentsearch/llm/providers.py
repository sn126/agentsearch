"""LLM providers behind the gateway. Canonical wire format: Anthropic Messages.

  FakeProvider          deterministic responses, for CI and dev (AS_LLM_PROVIDER=fake)
  AnthropicProvider     Claude through the official SDK: first-party API, Bedrock (Mantle) or Vertex, raw passthrough
  OpenAICompatProvider  Chat Completions endpoints (llm/openai_compat.py)
  Router                picks the adapter for each request from the model's descriptor (llm/routing.py)

Provider contract: see llm/base.py.
"""
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

from agentsearch.config import settings
from agentsearch.llm.base import CallContext, Event, Provider, ProviderError, error_body, parse_sse
from agentsearch.llm.capabilities import KNOWN_MODELS, ModelSpec
from agentsearch.llm.schemagen import generate_structured
from agentsearch.llm.tiers import TIERS

__all__ = ["AnthropicProvider", "CallContext", "Event", "FakeProvider", "Provider", "ProviderError", "Router",
           "get_provider", "parse_sse", "prepare_body"]

FALLBACK_BETA = "server-side-fallback-2026-07-01"

# ---------------------------------------------------------------- fake


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(b.get("text", ""))
    return "\n".join(parts)


def _last_user(messages: list[dict]) -> dict | None:
    for m in reversed(messages):
        if m.get("role") == "user":
            return m
    return None


def _has_tool_result(msg: dict | None) -> bool:
    c = (msg or {}).get("content")
    return isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)


def _ntok(s: str) -> int:
    return max(1, len(s) // 4)


# A question containing this marker makes the fake model stream malformed tool JSON when the tools ask for eager
# input streaming (unvalidated), and valid JSON when they do not (the server buffers and validates).
MALFORMED_TOOL_JSON = "MALFORMED-TOOL-JSON"
_RAW_JSON = "_raw_json"


class FakeProvider:
    """Deterministic: same request -> same response (ids derive from a hash of the body)."""

    def _plan(self, body: dict) -> tuple[list[dict], str]:
        """-> (content blocks, stop_reason)."""
        fmt = (body.get("output_config") or {}).get("format")
        h = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
        if isinstance(fmt, dict) and isinstance(fmt.get("schema"), dict):
            # structured output takes precedence over the tool step (the final research call)
            return [{"type": "text", "text": json.dumps(generate_structured(fmt["schema"]))}], "end_turn"
        last = _last_user(body.get("messages") or [])
        tools = body.get("tools") or []
        if any(t.get("name") == "search" for t in tools) and not _has_tool_result(last):
            objective = _text_of((last or {}).get("content"))
            block = {"type": "tool_use", "id": f"toolu_fake_{h[:16]}", "name": "search",
                     "input": {"objective": objective, "queries": []}}
            if MALFORMED_TOOL_JSON in objective and any(t.get("eager_input_streaming") for t in tools):
                # eager input streaming: the server passes the model's raw tool JSON through unvalidated
                block[_RAW_JSON] = '{"objective": "' + objective.replace('"', "") + '", "queries": [x]}'
            return [block], "tool_use"
        if "UNSUPPORTED-QUESTION" in json.dumps(body, default=str):  # a "found nothing" answer that still cites S1
            return [{"type": "text", "text": "I could not find anything about that in your documents [S1].\n\n"
                                             "Support: none\nConfidence: low"}], "end_turn"
        return [{"type": "text", "text": "Based on the retrieved sources [S1] and [S2], here is the answer."}], "end_turn"

    def _message(self, body: dict) -> dict:
        blocks, stop = self._plan(body)
        h = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:24]
        in_tok = _ntok(json.dumps({k: body.get(k) for k in ("system", "messages", "tools")}, default=str))
        out_tok = _ntok(json.dumps(blocks))
        return {
            "id": f"msg_fake_{h}", "type": "message", "role": "assistant",
            "model": body.get("model") or settings().model, "content": blocks, "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": in_tok, "output_tokens": out_tok, "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0},
        }

    async def create(self, body: dict, ctx: CallContext) -> dict:
        msg = self._message(body)
        msg["content"] = [{k: v for k, v in b.items() if k != _RAW_JSON} for b in msg["content"]]
        return msg

    async def stream(self, body: dict, ctx: CallContext) -> AsyncIterator[Event]:
        msg = self._message(body)
        return self._events(msg)

    async def _events(self, msg: dict) -> AsyncIterator[Event]:
        usage = msg["usage"]
        start = {**msg, "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 1}}
        yield "message_start", {"type": "message_start", "message": start}
        yield "ping", {"type": "ping"}
        for i, b in enumerate(msg["content"]):
            if b["type"] == "text":
                yield "content_block_start", {"type": "content_block_start", "index": i,
                                              "content_block": {"type": "text", "text": ""}}
                text = b["text"]
                for j in range(0, len(text), 24):
                    yield "content_block_delta", {"type": "content_block_delta", "index": i,
                                                  "delta": {"type": "text_delta", "text": text[j:j + 24]}}
            else:
                yield "content_block_start", {"type": "content_block_start", "index": i, "content_block": {
                    "type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}}
                pj = b.get(_RAW_JSON) or json.dumps(b["input"])
                for j in range(0, len(pj), 16):
                    yield "content_block_delta", {"type": "content_block_delta", "index": i,
                                                  "delta": {"type": "input_json_delta", "partial_json": pj[j:j + 16]}}
            yield "content_block_stop", {"type": "content_block_stop", "index": i}
        yield "message_delta", {"type": "message_delta",
                                "delta": {"stop_reason": msg["stop_reason"], "stop_sequence": None},
                                "usage": {"output_tokens": usage["output_tokens"]}}
        yield "message_stop", {"type": "message_stop"}




# ---------------------------------------------------------------- anthropic


def _spec_of(body: dict, ctx: CallContext) -> ModelSpec:
    if ctx.spec is not None:
        return ctx.spec
    from agentsearch.llm.routing import routing

    return routing().spec(body.get("model")) or KNOWN_MODELS["claude-opus-5-5"]


def prepare_body(body: dict, ctx: CallContext) -> dict:
    """Apply the model's request rules (from its descriptor) to a caller's request body."""
    b = dict(body)
    b.setdefault("model", settings().model)
    spec = _spec_of(b, ctx)
    platform = ctx.endpoint.platform if ctx.endpoint is not None else "api"
    th = (b.get("thinking") or {}).get("type")
    if th == "enabled" or (th == "disabled" and not spec.thinking_disable):
        b.pop("thinking")  # budget_tokens is gone on every current model; some cannot disable thinking
    tc = b.get("tool_choice")
    if isinstance(tc, dict) and tc.get("type") in ("any", "tool") and not spec.forced_tool_choice:
        b.pop("tool_choice")  # forced tool use is not supported
    oc = dict(b.get("output_config") or {})
    if spec.effort:
        if "effort" not in oc and ctx.tier in TIERS:
            oc["effort"] = TIERS[ctx.tier].effort
    else:
        oc.pop("effort", None)
    if oc:
        b["output_config"] = oc
    else:
        b.pop("output_config", None)
    if not spec.sampling_params:
        for k in ("temperature", "top_p", "top_k"):
            b.pop(k, None)
    if spec.server_fallbacks and platform == "api":
        b.setdefault("fallbacks", "default")
    else:
        b.pop("fallbacks", None)  # Bedrock / Vertex / Haiku: no server-side fallback
    b.pop("betas", None)
    if ctx.spec is not None:
        b["model"] = spec.upstream_id
    return b


def _beta_header(ctx: CallContext, fallbacks: bool = True) -> str:
    vals = [v.strip() for v in (ctx.beta_header or "").split(",") if v.strip()]
    if not fallbacks:
        vals = [v for v in vals if v != FALLBACK_BETA]
    elif FALLBACK_BETA not in vals:
        vals.append(FALLBACK_BETA)
    return ",".join(vals)


def anthropic_client(endpoint=None) -> Any:
    """The official SDK client for an endpoint's platform (default credential chain of that platform)."""
    import anthropic

    platform = endpoint.platform if endpoint is not None else "api"
    if platform == "bedrock":
        return anthropic.AsyncAnthropicBedrockMantle(aws_region=endpoint.region)
    if platform == "vertex":
        return anthropic.AsyncAnthropicVertex(project_id=endpoint.project_id, region=endpoint.region or "global")
    if endpoint is not None and endpoint.base_url:
        return anthropic.AsyncAnthropic(base_url=endpoint.base_url)
    return anthropic.AsyncAnthropic()  # ANTHROPIC_API_KEY / auth token / profile


class AnthropicProvider:
    """Forwards via the official SDK with raw JSON passthrough, so the caller receives upstream's exact JSON/SSE
    shapes (`client.post(..., cast_to=httpx2.Response)`). The SDK's Bedrock (Mantle) and Vertex clients rewrite the
    URL and auth; the body stays Anthropic Messages."""

    def __init__(self, client: Any = None, endpoint=None):
        self._client = client
        self.endpoint = endpoint

    @property
    def client(self):
        if self._client is None:
            self._client = anthropic_client(self.endpoint)
        return self._client

    def _options(self, ctx: CallContext, body: dict) -> dict:
        platform = self.endpoint.platform if self.endpoint is not None else "api"
        beta = _beta_header(ctx, fallbacks="fallbacks" in body)
        opts: dict[str, Any] = {"headers": {"anthropic-beta": beta}} if beta else {}
        if platform == "api":
            opts["params"] = {"beta": "true"}
        return opts

    @staticmethod
    def _wrap(e: Exception) -> ProviderError:
        import anthropic

        if isinstance(e, anthropic.APIStatusError):
            body = e.body if isinstance(e.body, dict) else None
            return ProviderError(e.status_code, body, str(e))
        return ProviderError(502, None, f"upstream connection error: {e}")

    def _ctx(self, ctx: CallContext) -> CallContext:
        return ctx if ctx.endpoint is not None or self.endpoint is None else replace(ctx, endpoint=self.endpoint)

    async def create(self, body: dict, ctx: CallContext) -> dict:
        import anthropic
        import httpx2

        ctx = self._ctx(ctx)
        b = prepare_body(body, ctx)
        b.pop("stream", None)
        try:
            resp = await self.client.post("/v1/messages", cast_to=httpx2.Response, body=b,
                                          options=self._options(ctx, b))
        except anthropic.AnthropicError as e:
            raise self._wrap(e) from e
        return resp.json()

    async def stream(self, body: dict, ctx: CallContext) -> AsyncIterator[Event]:
        import anthropic
        import httpx2

        ctx = self._ctx(ctx)
        b = prepare_body(body, ctx)
        b["stream"] = True
        try:
            resp = await self.client.post("/v1/messages", cast_to=httpx2.Response, body=b,
                                          options=self._options(ctx, b), stream=True)
        except anthropic.AnthropicError as e:
            raise self._wrap(e) from e
        return self._iter(resp)

    @staticmethod
    async def _iter(resp) -> AsyncIterator[Event]:
        try:
            async for ev in parse_sse(resp.aiter_lines()):
                yield ev
        finally:
            await resp.aclose()


# ---------------------------------------------------------------- router


class Router:
    """Routes each request to its model's endpoint adapter (one adapter instance per endpoint)."""

    def __init__(self, adapters: dict[str, Provider] | None = None):
        self._adapters: dict[str, Provider] = dict(adapters or {})

    def _adapter(self, endpoint) -> Provider:
        a = self._adapters.get(endpoint.name)
        if a is None:
            if endpoint.provider == "anthropic":
                a = AnthropicProvider(endpoint=endpoint)
            else:
                from agentsearch.llm.openai_compat import OpenAICompatProvider

                a = OpenAICompatProvider(endpoint)
            self._adapters[endpoint.name] = a
        return a

    def route(self, body: dict, ctx: CallContext) -> tuple[Provider, CallContext]:
        from agentsearch.llm.routing import RoutingError, admit

        try:
            spec, endpoint = admit(body)
        except RoutingError as e:
            raise ProviderError(e.status, error_body(e.etype, str(e)), str(e)) from e
        return self._adapter(endpoint), replace(ctx, spec=spec, endpoint=endpoint)

    async def create(self, body: dict, ctx: CallContext) -> dict:
        a, c = self.route(body, ctx)
        return await a.create(body, c)

    async def stream(self, body: dict, ctx: CallContext) -> AsyncIterator[Event]:
        a, c = self.route(body, ctx)
        return await a.stream(body, c)


def get_provider() -> Provider:
    return FakeProvider() if settings().llm_provider == "fake" else Router()
