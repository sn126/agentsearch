"""`agentsearch model doctor`: probe a configured model with small contract calls and classify it into a tier.

Probes (each a real call through the model's adapter, Anthropic Messages in and out):
  text            plain text: "Reply with exactly the word: pong"
  tool_round_trip a tool call with the right arguments, then the tool result back and an answer that uses it
  parallel_tools  two independent tool calls in one assistant message
  agent_tool_call the agent's own tools (search / extract / list_documents / query_documents): a call whose input validates
  structured      schema-constrained JSON (declared mode first; strict_schema/grammar fall back to json_mode, then
                  to prompt-only), validated with jsonschema and checked for the right values
  context         optional (--context-probe N): a needle at the start of about N tokens of filler

Classification (capabilities.classify): text and structured output are the floor (else T0); a tool round trip and
≥ 32K context make T2; parallel tools and ≥ 200K context make T1. The model class caps it: frontier → T1, open
models → T2, open models under 20 B parameters → T3. `--save` records the result in AS_MODEL_DOCTOR_FILE, where
routing applies it (a measurement can only lower the configured tier).
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema

from agentsearch.llm.base import CallContext, Provider, ProviderError
from agentsearch.llm.capabilities import ModelSpec, ProbeResults, classify

WEATHER_TOOL = {
    "name": "get_weather", "description": "Current weather for one city.",
    "input_schema": {"type": "object", "properties": {"city": {"type": "string", "description": "City name"}},
                     "required": ["city"], "additionalProperties": False},
}
EXTRACT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["doc_type", "number", "amount", "currency", "parties"],
    "properties": {
        "doc_type": {"type": "string", "enum": ["invoice", "contract", "purchase_order", "other"]},
        "number": {"type": "string"},
        "amount": {"type": "number"},
        "currency": {"type": "string", "enum": ["EUR", "USD", "GBP", "other"]},
        "parties": {"type": "array", "items": {"type": "string"}},
    },
}
EXTRACT_TEXT = ("Extract the fields from this document. Document: 'INVOICE INV-1042. Seller: Acme GmbH. "
                "Buyer: Globex Ltd. Total due: EUR 1,250.00 within 30 days.'")
NEEDLE = "The vault access code is HERON-4471."
AGENT_SYSTEM = ("You answer questions about a company's documents. You must use the tools to look things up; "
                "never answer from memory.")
PROMPTS = {
    "text": "Reply with exactly the word: pong",
    "tool": "What is the weather in Paris right now? Use the get_weather tool.",
    "parallel": "Get the current weather in Paris and in Tokyo. Call get_weather for both cities at once, "
                "in the same turn.",
    "agent": "Find our refund policy for enterprise customers.",
}


def probe_name(body: Any) -> str:
    """Which probe a request (Anthropic or Chat Completions shape) belongs to: fixtures are keyed by it."""
    s = json.dumps(body, default=str)
    if "HERON-4471" in s:
        return "context"
    if "INV-1042" in s:
        return "structured"
    if "refund policy" in s:
        return "agent"
    if "Paris and in Tokyo" in s:
        return "parallel"
    if "Paris right now" in s:
        return "tool_result" if ('"tool_result"' in s or '"role": "tool"' in s) else "tool"
    return "text"


def _text(msg: dict) -> str:
    return "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text")


def _tool_uses(msg: dict) -> list[dict]:
    return [b for b in msg.get("content") or [] if b.get("type") == "tool_use"]


def _strip_fences(t: str) -> str:
    t = t.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.rsplit("```", 1)[0]
    return t.strip()


class Doctor:
    def __init__(self, provider: Provider, spec: ModelSpec, endpoint=None, max_tokens: int = 4000):
        self.provider, self.spec, self.endpoint = provider, spec, endpoint
        self.max_tokens = min(max_tokens, spec.max_output_tokens)
        self.calls: list[dict[str, Any]] = []

    async def call(self, probe: str, spec: ModelSpec | None = None, **body: Any) -> dict | None:
        spec = spec or self.spec
        req = {"model": spec.name, "max_tokens": self.max_tokens, **body}
        t0 = time.perf_counter()
        try:
            msg = await self.provider.create(req, CallContext(tier="base", spec=spec, endpoint=self.endpoint))
            err = None
        except ProviderError as e:
            msg, err = None, f"{e.status}: {str(e)[:200]}"
        self.calls.append({"probe": probe, "ms": round((time.perf_counter() - t0) * 1000), "error": err,
                           "stop_reason": (msg or {}).get("stop_reason"), "usage": (msg or {}).get("usage")})
        return msg

    async def text(self) -> bool:
        m = await self.call("text", messages=[{"role": "user", "content": PROMPTS["text"]}])
        return bool(m and m.get("stop_reason") in ("end_turn", "stop_sequence") and "pong" in _text(m).lower())

    async def tool_round_trip(self) -> bool:
        msgs: list[dict] = [{"role": "user", "content": PROMPTS["tool"]}]
        m = await self.call("tool", messages=msgs, tools=[WEATHER_TOOL])
        tus = _tool_uses(m or {})
        if not m or m.get("stop_reason") != "tool_use" or not tus:
            return False
        tu = tus[0]
        if tu.get("name") != "get_weather" or "paris" not in str((tu.get("input") or {}).get("city", "")).lower():
            return False
        msgs += [{"role": "assistant", "content": m["content"]},
                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": t["id"],
                                               "content": json.dumps({"temperature_c": 17, "conditions": "light rain"})}
                                              for t in tus]}]
        m2 = await self.call("tool_result", messages=msgs, tools=[WEATHER_TOOL])
        return bool(m2 and m2.get("stop_reason") == "end_turn" and "17" in _text(m2))

    async def parallel_tools(self) -> bool:
        m = await self.call("parallel", messages=[{"role": "user", "content": PROMPTS["parallel"]}],
                            tools=[WEATHER_TOOL])
        cities = {str((t.get("input") or {}).get("city", "")).lower() for t in _tool_uses(m or {})
                  if t.get("name") == "get_weather"}
        return any("paris" in c for c in cities) and any("tokyo" in c for c in cities)

    async def agent_tool_call(self) -> bool:
        from pydantic import ValidationError

        from agentsearch.agent.tools import ExtractInput, ListInput, SearchInput, tool_defs

        m = await self.call("agent", system=AGENT_SYSTEM, tools=tool_defs(eager_input_streaming=False),
                            messages=[{"role": "user", "content": PROMPTS["agent"]}])
        tus = _tool_uses(m or {})
        if not m or m.get("stop_reason") != "tool_use" or not tus:
            return False
        from agentsearch.facts.query import QueryInput
        models = {"search": SearchInput, "extract": ExtractInput, "list_documents": ListInput,
                  "query_documents": QueryInput}
        try:
            for t in tus:
                models[t["name"]].model_validate(t.get("input") or {})
        except (KeyError, ValidationError):
            return False
        return True

    async def structured(self) -> tuple[bool, str | None]:
        order = [self.spec.structured_output]
        if self.spec.structured_output in ("strict_schema", "grammar"):
            order += ["json_mode", "none"]
        elif self.spec.structured_output == "json_mode":
            order += ["none"]
        for mode in order:
            spec = replace(self.spec, structured_output=mode)
            m = await self.call("structured", spec=spec, messages=[{"role": "user", "content": EXTRACT_TEXT}],
                                output_config={"format": {"type": "json_schema", "schema": EXTRACT_SCHEMA}})
            if not m or m.get("stop_reason") not in ("end_turn", "stop_sequence"):
                continue
            try:
                v = json.loads(_text(m) if mode in ("strict_schema", "grammar") else _strip_fences(_text(m)))
                jsonschema.validate(v, EXTRACT_SCHEMA)
            except (ValueError, jsonschema.ValidationError):
                continue
            if v["doc_type"] == "invoice" and abs(float(v["amount"]) - 1250) < 0.01 and v["currency"] == "EUR":
                return True, mode
        return False, None

    async def context(self, tokens: int) -> bool:
        filler = " ".join(f"Line {i}: nothing of note happened here today." for i in range(tokens // 11))
        m = await self.call("context", messages=[{"role": "user", "content": (
            f"{NEEDLE}\n\n{filler}\n\nWhat is the vault access code stated at the very start? Reply with the code "
            "only.")}])
        return bool(m and "HERON-4471" in _text(m))

    async def run(self, context_probe: int = 0, discovered: dict[str, Any] | None = None) -> dict[str, Any]:
        disc = discovered or {}
        p = ProbeResults()
        p.text = await self.text()
        p.tool_round_trip = await self.tool_round_trip() if self.spec.tool_calling == "native" else False
        p.parallel_tools = await self.parallel_tools() if p.tool_round_trip else False
        p.agent_tool_call = await self.agent_tool_call() if p.tool_round_trip else False
        p.structured, p.structured_mode = await self.structured()
        ctx_tokens = int(disc.get("context_tokens") or self.spec.context_tokens)
        if context_probe:
            if not await self.context(context_probe):
                p.notes.append(f"context probe of about {context_probe} tokens failed: effective context is smaller "
                               "(Ollama: set OLLAMA_CONTEXT_LENGTH; vLLM: --max-model-len)")
                ctx_tokens = min(ctx_tokens, context_probe - 1)
        p.context_tokens = ctx_tokens
        params_b = disc.get("params_b") if disc.get("params_b") is not None else self.spec.params_b
        tier, reasons = classify(p, self.spec.model_class, params_b, ctx_tokens)
        return {
            "model": self.spec.name, "endpoint": self.spec.endpoint, "upstream": self.spec.upstream_id,
            "model_class": self.spec.model_class, "params_b": params_b, "context_tokens": ctx_tokens,
            "declared_tier": self.spec.tier, "tier": tier, "reasons": reasons + p.notes,
            "structured_mode": p.structured_mode, "parallel_tools": bool(p.parallel_tools),
            "probes": {k: v for k, v in asdict(p).items() if k not in ("notes", "structured_mode", "context_tokens")},
            "calls": self.calls, "at": datetime.now(UTC).isoformat(timespec="seconds"),
        }


async def discover(endpoint, spec: ModelSpec, transport=None) -> dict[str, Any]:
    """Best-effort facts from an OpenAI-compatible server: vLLM's /v1/models max_model_len, Ollama's /api/show
    context length and parameter count. Failures are ignored (the declared descriptor stands)."""
    import httpx

    out: dict[str, Any] = {}
    if endpoint is None or endpoint.provider != "openai_compat" or not endpoint.base_url:
        return out
    base = endpoint.base_url.rstrip("/")
    async with httpx.AsyncClient(transport=transport, timeout=10.0) as c:
        try:
            r = await c.get(f"{base}/models")
            for m in (r.json().get("data") or []) if r.status_code == 200 else []:
                if m.get("id") == spec.upstream_id and m.get("max_model_len"):
                    out["context_tokens"] = int(m["max_model_len"])
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        root = base.removesuffix("/v1")
        try:
            r = await c.post(f"{root}/api/show", json={"model": spec.upstream_id})
            if r.status_code == 200:
                info = r.json().get("model_info") or {}
                for k, v in info.items():
                    if k.endswith(".context_length") and "context_tokens" not in out:
                        out["context_tokens"] = int(v)
                    if k == "general.parameter_count":
                        out["params_b"] = round(int(v) / 1e9, 1)
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
    return out


def save(result: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text()) if path.exists() else {}
    data.setdefault("models", {})[result["model"]] = {
        k: result[k] for k in ("tier", "structured_mode", "parallel_tools", "context_tokens", "params_b", "at",
                               "probes", "reasons")}
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")


async def doctor(model: str, *, endpoint_name: str | None = None, context_probe: int = 0,
                 provider: Provider | None = None, transport=None) -> dict[str, Any]:
    """Probe a model from the routing config (llm/routing.py). `provider`/`transport` replace the network (tests)."""
    from agentsearch.llm.providers import AnthropicProvider
    from agentsearch.llm.routing import RoutingError, routing

    r = routing()
    spec = r.declared(model)  # measure from the declared descriptor, not from the last measurement
    if spec is None:
        raise RoutingError(f"unknown model {model!r}: add it to the models file (AS_MODELS_FILE)")
    if endpoint_name:
        spec = replace(spec, endpoint=endpoint_name)
    ep = r.endpoint_of(spec)
    if provider is None:
        if ep.provider == "anthropic":
            provider = AnthropicProvider(endpoint=ep)
        else:
            from agentsearch.llm.openai_compat import OpenAICompatProvider

            provider = OpenAICompatProvider(ep, transport=transport)
    disc = await discover(ep, spec, transport)
    return await Doctor(provider, spec, ep).run(context_probe, disc)
