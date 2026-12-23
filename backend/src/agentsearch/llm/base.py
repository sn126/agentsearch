"""Provider contract shared by every adapter. The wire format is Anthropic Messages, everywhere.

  create(body, ctx) -> message dict
  stream(body, ctx) -> async iterator of `(sse_event_name, data_dict)` events. The upstream request is made, and
                       errors are raised as ProviderError, before the iterator is returned, so the gateway can set
                       the HTTP status.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from agentsearch.llm.capabilities import ModelSpec
    from agentsearch.llm.routing import Endpoint

Event = tuple[str, dict]


@dataclass
class CallContext:
    tier: str | None = None
    beta_header: str | None = None  # caller's anthropic-beta header, merged on forward
    spec: ModelSpec | None = None  # the routed model's descriptor (set by the router)
    endpoint: Endpoint | None = None


class ProviderError(Exception):
    def __init__(self, status: int, body: dict | None = None, message: str = ""):
        super().__init__(message or f"provider error {status}")
        self.status = status
        self.body = body or {"type": "error", "error": {"type": "api_error", "message": message or "upstream error"}}


def error_body(etype: str, message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": etype, "message": message}}


class Provider(Protocol):
    async def create(self, body: dict, ctx: CallContext) -> dict: ...
    async def stream(self, body: dict, ctx: CallContext) -> AsyncIterator[Event]: ...


async def parse_sse(lines: AsyncIterator[str]) -> AsyncIterator[Event]:
    """SSE lines -> (event name, JSON payload). A `[DONE]` sentinel (Chat Completions) ends the stream."""
    name, data = None, []
    async for line in lines:
        if line == "":
            if data:
                raw = "\n".join(data)
                if raw.strip() == "[DONE]":
                    return
                payload = json.loads(raw)
                yield name or payload.get("type", "message"), payload
            name, data = None, []
        elif line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
    if data:
        raw = "\n".join(data)
        if raw.strip() != "[DONE]":
            payload = json.loads(raw)
            yield name or payload.get("type", "message"), payload
