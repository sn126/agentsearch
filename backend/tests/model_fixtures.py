"""Recorded model fixtures: replay (offline, CI) and record (live) transports for the model layer tests.

A fixture file (tests/llm/fixtures/*.json):
  {"model": ..., "provider": "openai_compat" | "anthropic", "source": "<how it was made>",
   "discover": {"models": <GET /models body>, "show": <POST /api/show body>} (openai_compat, optional),
   "responses": {<key>: {"status": 200, "content_type": "...", "body": <JSON value or SSE text>}}}
Keys come from a key function over the request body (doctor.probe_name for doctor probes, contract_key for the
tool-loop contract), so replay needs no request order.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import httpx2

FIXTURES = Path(__file__).parent / "llm" / "fixtures"


def load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


def _content(entry: dict[str, Any]) -> bytes:
    b = entry["body"]
    return (b if isinstance(b, str) else json.dumps(b)).encode()


def contract_key(body: dict[str, Any]) -> str:
    """Tool-loop contract scenario of a request (Anthropic or Chat Completions body)."""
    if body.get("response_format") or (body.get("output_config") or {}).get("format"):
        return "extract"
    if not body.get("tools"):
        return "answer"
    n = sum(1 for m in body.get("messages") or [] if m.get("role") == "assistant")
    return "plan" if n == 0 else f"read{n}"


def replay_transport(fx: dict[str, Any], key: Callable[[dict], str]) -> httpx.MockTransport:
    """httpx transport for OpenAI-compatible fixtures. Unknown keys answer 599 (fails the test loudly)."""
    disc = fx.get("discover") or {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path.endswith("/models"):
            return httpx.Response(200, json=disc["models"]) if "models" in disc else httpx.Response(404)
        if req.url.path.endswith("/api/show"):
            return httpx.Response(200, json=disc["show"]) if "show" in disc else httpx.Response(404)
        k = key(json.loads(req.content))
        e = fx["responses"].get(k)
        if e is None:
            return httpx.Response(599, json={"error": {"message": f"no fixture for {k}"}})
        return httpx.Response(e.get("status", 200), content=_content(e),
                              headers={"content-type": e.get("content_type", "application/json")})

    return httpx.MockTransport(handler)


def replay_transport2(fx: dict[str, Any], key: Callable[[dict], str]) -> httpx2.MockTransport:
    """httpx2 transport (the anthropic SDK's) for Anthropic-shape fixtures."""

    def handler(req: httpx2.Request) -> httpx2.Response:
        k = key(json.loads(req.content))
        e = fx["responses"].get(k)
        if e is None:
            return httpx2.Response(599, json={"type": "error", "error": {"type": "api_error",
                                                                         "message": f"no fixture for {k}"}})
        return httpx2.Response(e.get("status", 200), content=_content(e),
                               headers={"content-type": e.get("content_type", "application/json")})

    return httpx2.MockTransport(handler)


class RecordingTransport(httpx.AsyncBaseTransport):
    """Forwards to the network and keeps each response under its key (the last one wins)."""

    def __init__(self, key: Callable[[dict], str]):
        self.inner = httpx.AsyncHTTPTransport()
        self.key = key
        self.responses: dict[str, dict[str, Any]] = {}
        self.discover: dict[str, Any] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        resp = await self.inner.handle_async_request(request)
        raw = b"".join([c async for c in resp.stream])
        await resp.aclose()
        ctype = resp.headers.get("content-type", "application/json")
        text = raw.decode()
        if request.method == "GET" and request.url.path.endswith("/models"):
            if resp.status_code == 200:
                self.discover["models"] = json.loads(text)
        elif request.url.path.endswith("/api/show"):
            if resp.status_code == 200:
                d = json.loads(text)
                self.discover["show"] = {"model_info": {k: v for k, v in (d.get("model_info") or {}).items()
                                                        if k.endswith(".context_length")
                                                        or k == "general.parameter_count"}}
        else:
            body = json.loads(text) if "json" in ctype and text else text
            self.responses[self.key(json.loads(request.content))] = {
                "status": resp.status_code, "content_type": ctype, "body": body}
        return httpx.Response(resp.status_code, headers={"content-type": ctype}, content=raw)

    def save(self, path: Path, model: str, source: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        old = json.loads(path.read_text()) if path.exists() else {}
        responses = {**(old.get("responses") or {}), **self.responses}
        path.write_text(json.dumps({"model": model, "provider": "openai_compat", "source": source,
                                    "discover": self.discover or old.get("discover") or {},
                                    "responses": dict(sorted(responses.items()))}, indent=1) + "\n")
