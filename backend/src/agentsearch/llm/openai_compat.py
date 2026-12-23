"""`openai_compat` adapter: Anthropic Messages in and out, Chat Completions with tools on the wire.

Serves Azure OpenAI, vLLM, SGLang, Ollama, llama.cpp server and OpenAI-compatible gateways. Translation:
  request:  system (+ mid-conversation system messages) → system messages; text / image blocks → content parts;
            assistant tool_use → tool_calls; user tool_result → `tool` messages (before the user's other content);
            custom tools → functions (server tools are dropped); tool_choice auto/none/any/tool →
            auto/none/required/function; disable_parallel_tool_use → parallel_tool_calls=false;
            output_config.format json_schema → response_format json_schema (strict_schema, grammar) or json_object
            plus the schema in the system prompt (json_mode), or the prompt alone (none); effort → the model's
            `effort_param` if it has one; thinking, fallbacks, betas, cache_control, metadata are dropped.
  response: content → text block (a leading <think>...</think> and `reasoning` fields are dropped); tool_calls →
            tool_use blocks; finish_reason stop/length/tool_calls/content_filter → end_turn/max_tokens/tool_use/
            refusal; usage prompt/completion/cached tokens → input/output/cache_read tokens.
  stream:   Chat Completions chunks → message_start, content_block_start/delta/stop (text_delta,
            input_json_delta), message_delta (stop_reason + full usage), message_stop.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx

from agentsearch.llm.base import CallContext, Event, ProviderError, error_body, parse_sse

_THINK = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL)
_ERR_TYPES = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
              404: "not_found_error", 408: "timeout_error", 413: "request_too_large", 422: "invalid_request_error",
              429: "rate_limit_error", 503: "overloaded_error", 529: "overloaded_error"}
JSON_INSTRUCTION = ("Respond with only a JSON value (no prose, no code fences) that validates against this "
                    "JSON Schema:\n")


# ---------------------------------------------------------------- request


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            out.append(b.get("text", ""))
        elif isinstance(b, dict) and b.get("type") == "document":
            src = b.get("source") or {}
            if src.get("type") == "text":
                out.append(src.get("data", ""))
    return "\n".join(out)


def _tool_result_text(b: dict) -> str:
    t = _text(b.get("content"))
    return f"Error: {t}" if b.get("is_error") else t


def _image_part(b: dict) -> dict | None:
    src = b.get("source") or {}
    if src.get("type") == "base64":
        return {"type": "image_url", "image_url": {"url": f"data:{src.get('media_type')};base64,{src.get('data')}"}}
    if src.get("type") == "url":
        return {"type": "image_url", "image_url": {"url": src.get("url")}}
    return None


def to_chat_messages(system: Any, messages: list[dict]) -> list[dict]:
    out: list[dict] = []
    sys_text = _text(system)
    if sys_text:
        out.append({"role": "system", "content": sys_text})
    for m in messages or []:
        role, c = m.get("role"), m.get("content")
        if role == "system":
            out.append({"role": "system", "content": _text(c)})
            continue
        if isinstance(c, str):
            out.append({"role": role, "content": c})
            continue
        if role == "assistant":
            text = "".join(b.get("text", "") for b in c or [] if b.get("type") == "text")
            calls = [{"id": b["id"], "type": "function",
                      "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})}}
                     for b in c or [] if b.get("type") == "tool_use"]
            msg: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            if text or calls:
                out.append(msg)
            continue
        parts: list[dict] = []
        for b in c or []:
            t = b.get("type")
            if t == "tool_result":
                out.append({"role": "tool", "tool_call_id": b.get("tool_use_id"), "content": _tool_result_text(b)})
            elif t == "text":
                parts.append({"type": "text", "text": b.get("text", "")})
            elif t == "image":
                p = _image_part(b)
                if p:
                    parts.append(p)
            elif t == "document":
                parts.append({"type": "text", "text": _text([b])})
        if parts:
            if all(p["type"] == "text" for p in parts):
                out.append({"role": "user", "content": "\n".join(p["text"] for p in parts)})
            else:
                out.append({"role": "user", "content": parts})
    return out


def _tools(tools: list[dict], strict_ok: bool) -> list[dict]:
    out = []
    for t in tools or []:
        if t.get("type") not in (None, "custom"):
            continue  # Anthropic server tools (web search, code execution) have no Chat Completions equivalent
        fn = {"name": t["name"], "description": t.get("description", ""),
              "parameters": t.get("input_schema") or {"type": "object", "properties": {}}}
        if t.get("strict") and strict_ok:
            fn["strict"] = True
        out.append({"type": "function", "function": fn})
    return out


def _tool_choice(tc: dict | None) -> Any:
    if not isinstance(tc, dict):
        return None
    return {"auto": "auto", "none": "none", "any": "required"}.get(tc.get("type")) or (
        {"type": "function", "function": {"name": tc.get("name")}} if tc.get("type") == "tool" else None)


def to_chat_request(body: dict, ctx: CallContext) -> dict:
    spec = ctx.spec
    assert spec is not None
    system = body.get("system")
    oc = body.get("output_config") or {}
    fmt = oc.get("format") if isinstance(oc.get("format"), dict) else None
    req: dict[str, Any] = {"model": spec.upstream_id}
    response_format = None
    if fmt and fmt.get("type") == "json_schema":
        schema = fmt.get("schema") or {}
        mode = spec.structured_output
        if mode in ("strict_schema", "grammar"):
            response_format = {"type": "json_schema",
                               "json_schema": {"name": "output", "schema": schema, "strict": True}}
        else:
            if mode == "json_mode":
                response_format = {"type": "json_object"}
            system = (_text(system) + "\n\n" if _text(system) else "") + JSON_INSTRUCTION + json.dumps(schema)
    req["messages"] = to_chat_messages(system, body.get("messages") or [])
    if response_format:
        req["response_format"] = response_format
    max_tokens = int(body.get("max_tokens") or spec.max_output_tokens)
    req[spec.max_tokens_param] = min(max_tokens, spec.max_output_tokens)
    if spec.tool_calling == "native" and body.get("tools"):
        tools = _tools(body["tools"], spec.structured_output == "strict_schema")
        if tools:
            req["tools"] = tools
            tc = body.get("tool_choice")
            choice = _tool_choice(tc)
            if choice is not None:
                req["tool_choice"] = choice
            if isinstance(tc, dict) and tc.get("disable_parallel_tool_use") and spec.parallel_tools:
                req["parallel_tool_calls"] = False
    if body.get("stop_sequences"):
        req["stop"] = list(body["stop_sequences"])[:4]
    if spec.sampling_params:
        for k in ("temperature", "top_p"):
            if body.get(k) is not None:
                req[k] = body[k]
    if spec.effort_param and oc.get("effort"):
        req[spec.effort_param] = oc["effort"]
    req.update(spec.extra or {})
    if body.get("stream"):
        req["stream"] = True
        req["stream_options"] = {"include_usage": True}
    return req


# ---------------------------------------------------------------- response


def map_stop(finish: str | None, has_tool_calls: bool) -> str:
    if has_tool_calls and finish in (None, "stop", "tool_calls", "function_call"):
        return "tool_use"
    return {"length": "max_tokens", "content_filter": "refusal", "tool_calls": "tool_use",
            "function_call": "tool_use"}.get(finish or "stop", "end_turn")


def map_usage(u: dict | None) -> dict[str, int]:
    u = u or {}
    prompt = int(u.get("prompt_tokens") or 0)
    cached = int(((u.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
    return {"input_tokens": max(0, prompt - cached), "output_tokens": int(u.get("completion_tokens") or 0),
            "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}


def _msg_id(raw_id: str | None, seed: Any) -> str:
    return "msg_oc_" + (raw_id or hashlib.sha256(json.dumps(seed, default=str).encode()).hexdigest()[:24])


def _parse_args(args: Any) -> dict:
    if isinstance(args, dict):
        return args
    try:
        v = json.loads(args or "{}")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def from_chat_response(resp: dict, model: str) -> dict:
    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    blocks: list[dict] = []
    text = _THINK.sub("", msg.get("content") or "")
    if text:
        blocks.append({"type": "text", "text": text})
    calls = msg.get("tool_calls") or []
    for i, tc in enumerate(calls):
        fn = tc.get("function") or {}
        blocks.append({"type": "tool_use", "id": tc.get("id") or f"toolu_oc_{i}", "name": fn.get("name", ""),
                       "input": _parse_args(fn.get("arguments"))})
    return {"id": _msg_id(resp.get("id"), resp), "type": "message", "role": "assistant", "model": model,
            "content": blocks, "stop_reason": map_stop(choice.get("finish_reason"), bool(calls)),
            "stop_sequence": None, "usage": map_usage(resp.get("usage"))}


class _ThinkFilter:
    """Drops a leading <think>...</think> section from streamed text."""

    def __init__(self) -> None:
        self.buf, self.state = "", "start"  # start | think | pass

    def feed(self, s: str) -> str:
        if self.state == "pass":
            return s
        self.buf += s
        if self.state == "start":
            stripped = self.buf.lstrip()
            if not stripped:
                return ""
            if "<think>".startswith(stripped[:7]) and len(stripped) < 7:
                return ""  # could still become <think>
            if not stripped.startswith("<think>"):
                self.state, out, self.buf = "pass", self.buf, ""
                return out
            self.state = "think"
        if self.state == "think":
            end = self.buf.find("</think>")
            if end < 0:
                return ""
            out = self.buf[end + len("</think>"):].lstrip()
            self.state, self.buf = "pass", ""
            return out
        return ""

    def flush(self) -> str:
        out = self.buf if self.state == "start" else ""
        self.buf = ""
        return out


async def translate_stream(chunks: AsyncIterator[dict], model: str) -> AsyncIterator[Event]:
    """Chat Completions chunks -> Anthropic stream events."""
    started = False
    msg_id = None
    index = -1
    open_kind: str | None = None  # "text" | "tool"
    tool_blocks: dict[int, int] = {}  # chat tool_call index -> our block index
    finish = None
    usage: dict | None = None
    saw_tool = False
    think = _ThinkFilter()

    def start_event() -> Event:
        return "message_start", {"type": "message_start", "message": {
            "id": msg_id or _msg_id(None, model), "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}}}

    def stop_block() -> list[Event]:
        nonlocal open_kind
        if open_kind is None:
            return []
        open_kind = None
        return [("content_block_stop", {"type": "content_block_stop", "index": index})]

    def text_events(t: str) -> list[Event]:
        nonlocal index, open_kind
        if not t:
            return []
        evs: list[Event] = []
        if open_kind != "text":
            evs += stop_block()
            index += 1
            open_kind = "text"
            evs.append(("content_block_start", {"type": "content_block_start", "index": index,
                                                "content_block": {"type": "text", "text": ""}}))
        evs.append(("content_block_delta", {"type": "content_block_delta", "index": index,
                                            "delta": {"type": "text_delta", "text": t}}))
        return evs

    async for ch in chunks:
        if ch.get("error"):
            err = ch["error"]
            raise ProviderError(502, error_body("api_error", str(err.get("message") if isinstance(err, dict)
                                                                 else err)[:500]))
        msg_id = msg_id or (("msg_oc_" + ch["id"]) if ch.get("id") else None)
        if not started:
            started = True
            yield start_event()
        if ch.get("usage"):
            usage = ch["usage"]
        for choice in ch.get("choices") or []:
            delta = choice.get("delta") or {}
            for ev in text_events(think.feed(delta.get("content") or "")):
                yield ev
            for tc in delta.get("tool_calls") or []:
                saw_tool = True
                ti = int(tc.get("index", 0))
                fn = tc.get("function") or {}
                if ti not in tool_blocks:
                    for ev in stop_block():
                        yield ev
                    index += 1
                    tool_blocks[ti] = index
                    open_kind = "tool"
                    yield "content_block_start", {"type": "content_block_start", "index": index, "content_block": {
                        "type": "tool_use", "id": tc.get("id") or f"toolu_oc_{ti}", "name": fn.get("name", ""),
                        "input": {}}}
                args = fn.get("arguments")
                if args:
                    if tool_blocks[ti] != index:  # interleaved tool deltas: not expected from Chat Completions
                        raise ProviderError(502, error_body("api_error", "interleaved tool call deltas"))
                    yield "content_block_delta", {"type": "content_block_delta", "index": index, "delta": {
                        "type": "input_json_delta",
                        "partial_json": args if isinstance(args, str) else json.dumps(args)}}
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
    if not started:
        yield start_event()
    for ev in text_events(think.flush()):
        yield ev
    for ev in stop_block():
        yield ev
    u = map_usage(usage)
    yield "message_delta", {"type": "message_delta",
                            "delta": {"stop_reason": map_stop(finish, saw_tool), "stop_sequence": None},
                            "usage": u}
    yield "message_stop", {"type": "message_stop"}


# ---------------------------------------------------------------- provider


class OpenAICompatProvider:
    """One instance per endpoint. `transport` lets tests (and recorded fixtures) replace the network."""

    def __init__(self, endpoint, transport: httpx.AsyncBaseTransport | None = None):
        self.endpoint = endpoint
        self._transport = transport

    def _url_and_headers(self, ctx: CallContext) -> tuple[str, dict[str, str], dict[str, str]]:
        ep = self.endpoint
        base = (ep.base_url or "").rstrip("/")
        headers = {"content-type": "application/json"}
        params: dict[str, str] = {}
        key = os.environ.get(ep.api_key_env) if ep.api_key_env else None
        if ep.auth == "api-key":  # Azure OpenAI
            if key:
                headers["api-key"] = key
            params["api-version"] = ep.api_version or "2024-10-21"
            url = f"{base}/openai/deployments/{ctx.spec.upstream_id}/chat/completions"
        else:
            if key and ep.auth == "bearer":
                headers["authorization"] = f"Bearer {key}"
            url = f"{base}/chat/completions"
        return url, headers, params

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self._transport, timeout=httpx.Timeout(self.endpoint.timeout_s,
                                                                                    connect=10.0))

    @staticmethod
    def _error(status: int, text: str) -> ProviderError:
        msg = text[:500]
        try:
            j = json.loads(text)
            e = j.get("error") if isinstance(j, dict) else None
            msg = (e.get("message") if isinstance(e, dict) else str(e or j))[:500]
        except ValueError:
            pass
        etype = _ERR_TYPES.get(status, "api_error" if status >= 500 else "invalid_request_error")
        return ProviderError(status, error_body(etype, f"upstream: {msg}"), msg)

    async def create(self, body: dict, ctx: CallContext) -> dict:
        req = to_chat_request({**body, "stream": False}, ctx)
        url, headers, params = self._url_and_headers(ctx)
        try:
            async with self._client() as c:
                r = await c.post(url, json=req, headers=headers, params=params)
        except httpx.HTTPError as e:
            raise ProviderError(502, error_body("api_error", f"upstream connection error: {type(e).__name__}"),
                                str(e)) from e
        if r.status_code >= 400:
            raise self._error(r.status_code, r.text)
        try:
            return from_chat_response(r.json(), body.get("model") or ctx.spec.name)
        except ValueError as e:
            raise ProviderError(502, error_body("api_error", "upstream returned invalid JSON")) from e

    async def stream(self, body: dict, ctx: CallContext) -> AsyncIterator[Event]:
        req = to_chat_request({**body, "stream": True}, ctx)
        url, headers, params = self._url_and_headers(ctx)
        client = self._client()
        try:
            resp = await client.send(client.build_request("POST", url, json=req, headers=headers, params=params),
                                     stream=True)
        except httpx.HTTPError as e:
            await client.aclose()
            raise ProviderError(502, error_body("api_error", f"upstream connection error: {type(e).__name__}"),
                                str(e)) from e
        if resp.status_code >= 400:
            text = (await resp.aread()).decode(errors="replace")
            await resp.aclose()
            await client.aclose()
            raise self._error(resp.status_code, text)
        return self._iter(client, resp, body.get("model") or ctx.spec.name)

    @staticmethod
    async def _iter(client: httpx.AsyncClient, resp: httpx.Response, model: str) -> AsyncIterator[Event]:
        async def chunks() -> AsyncIterator[dict]:
            async for _name, payload in parse_sse(resp.aiter_lines()):
                yield payload

        try:
            async for ev in translate_stream(chunks(), model):
                yield ev
        finally:
            await resp.aclose()
            await client.aclose()
