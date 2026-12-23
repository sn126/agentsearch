"""One LLM step through the gateway.

Streams from the Anthropic-compatible gateway, appends `delta` events to the run log, and returns the assistant
content blocks as plain JSON (so the message history survives run checkpoints) plus stop_reason,
usage and a local cost estimate.
"""
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

FALLBACK_BETA = "server-side-fallback-2026-07-01"
_KEEP = {
    "text": ("type", "text"),
    "tool_use": ("type", "id", "name", "input"),
    "thinking": ("type", "thinking", "signature"),
    "redacted_thinking": ("type", "data"),
}


# prefix of the ValueError the SDK's stream accumulator raises for unparseable input_json_delta content
SDK_TOOL_JSON_ERROR = "Unable to parse tool parameter JSON"
log = logging.getLogger(__name__)


def buffered_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """The tools without eager input streaming: the server buffers and validates each tool input."""
    if not tools:
        return tools
    return [{k: v for k, v in t.items() if k != "eager_input_streaming"} for t in tools]


class LLMStepError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code, self.retryable = code, retryable


def price(usage: dict[str, Any], model: str | None = "claude-opus-5-5", requested: str | None = None) -> float:
    """Cost estimate from the model's descriptor (the gateway's metering is the authority; this feeds the status
    query and the run's cost). Unpriced models cost 0."""
    from agentsearch.llm.pricing import cost_usd
    return float(cost_usd(model, usage or {}, requested))


def block_to_json(block: Any) -> dict[str, Any]:
    d = block.model_dump(mode="json", exclude_none=True) if hasattr(block, "model_dump") else dict(block)
    keep = _KEEP.get(d.get("type"))
    if keep:
        d = {k: d[k] for k in keep if k in d}
        if d["type"] == "tool_use" and not isinstance(d.get("input"), dict):
            d["input"] = {}
    return d


def choose(p: dict[str, Any]):
    """-> (StageChoice, ModelSpec | None) for one call: the stage's model at the run's tier unless `model` is given.
    Raises LLMStepError (not retryable) when the routing config is refused (e.g. local_models_only breached)."""
    from agentsearch.llm.routing import RoutingError, routing, stage_for

    try:
        r = routing()
        r.validate()
        c = r.choose(stage_for(p), p["tier"])
    except RoutingError as e:
        raise LLMStepError("model_routing_refused", str(e)[:500]) from e
    model = p.get("model") or c.model
    return c, r.spec(model)


def build_request(p: dict[str, Any]) -> dict[str, Any]:
    from agentsearch.llm.tiers import TIERS

    tier = TIERS[p["tier"]]
    c, spec = choose(p)
    oc: dict[str, Any] = {"effort": c.effort or tier.effort}
    if p.get("output_schema"):
        oc["format"] = {"type": "json_schema", "schema": p["output_schema"]}
    max_tokens = int(p.get("max_tokens") or c.max_tokens)
    if spec is not None:
        max_tokens = min(max_tokens, spec.max_output_tokens)
    req: dict[str, Any] = {
        "model": p.get("model") or c.model,
        "max_tokens": max_tokens,
        "messages": p["messages"],
        "output_config": oc,
        "betas": [FALLBACK_BETA],
        "fallbacks": "default",
    }
    if p.get("system"):
        req["system"] = p["system"]
    if p.get("thinking"):  # e.g. {"type": "disabled"} for the quick stage; the gateway drops what a model refuses
        req["thinking"] = p["thinking"]
    if p.get("tools"):
        req["tools"] = p["tools"]
        if p.get("tool_choice"):
            req["tool_choice"] = {"type": p["tool_choice"]}  # only "auto"/"none": no forced tool use
    return req


async def _default_emit(run_id: str, type_: str, data: dict) -> int:
    from agentsearch import runlog
    return await runlog.append(run_id, type_, data)


def _default_client(reservation_id: str):
    from agentsearch.llm.client import anthropic_client
    return anthropic_client(reservation_id)


def _heartbeat(detail: Any = None) -> None:
    from agentsearch.tasks import activity
    activity.heartbeat(detail)


_WS_CACHE: dict[str, str] = {}
_WS_CACHE_MAX = 512
WORKSPACE_LOOKUP_S = 5.0


async def _tenant_of_run(run_id: str) -> str | None:
    # The workflows pass no tenant_id to the LLM step; a run id maps to exactly one tenant. Read-only lookup of
    # that mapping on the system role (the tenant is not known yet, so RLS cannot be set).
    from agentsearch import db
    async with db.system_conn() as conn:
        row = await (await conn.execute("SELECT tenant_id FROM run WHERE id = %s", (str(run_id),))).fetchone()
    return str(row["tenant_id"]) if row else None


async def default_workspace(p: dict[str, Any]) -> str:
    """Workspace block for the run's tenant, cached per run so every step sends the same system prompt (prompt
    cache). Never fails the step: on any error the prompt goes out without it."""
    import asyncio
    import logging

    key = str(p.get("run_id"))
    if key in _WS_CACHE:
        return _WS_CACHE[key]
    from agentsearch.agent.workspace import workspace_context

    async def lookup() -> str:
        tid = p.get("tenant_id") or await _tenant_of_run(key)
        return await workspace_context(tid) if tid else ""

    try:
        text = await asyncio.wait_for(lookup(), WORKSPACE_LOOKUP_S)
    except Exception as e:
        logging.getLogger(__name__).warning("workspace context unavailable for run %s: %s", key, e)
        return ""
    if len(_WS_CACHE) >= _WS_CACHE_MAX:
        _WS_CACHE.pop(next(iter(_WS_CACHE)))
    _WS_CACHE[key] = text
    return text


def with_workspace(system: str, workspace: str) -> str:
    return f"{system}\n\n{workspace}" if workspace and workspace not in system else system


def final_prices(tier: str) -> dict[str, list[float]]:
    """USD per token [uncached input, output] of the models answering a run's final call (stage `answer` for chat,
    `extract` for a structured result) at this tier. Uncached input, as the gateway prices a call before admitting
    it (llm/pricing.affordable_max_tokens). Unpriced models are absent (token budgets bound them)."""
    from agentsearch.llm.pricing import price_for
    from agentsearch.llm.routing import RoutingError, routing

    out = {}
    for stage in ("answer", "extract"):
        try:
            pr = price_for(routing().choose(stage, tier).model)
        except RoutingError:
            continue
        if pr is not None:
            out[stage] = [float(pr.input) / 1e6, float(pr.output) / 1e6]
    return out


async def run_step(p: dict[str, Any], *, client_factory: Callable[[str], Any] | None = None,
                   emit: Callable[..., Awaitable[int]] | None = None,
                   workspace: Callable[[dict[str, Any]], Awaitable[str]] | None = None) -> dict[str, Any]:
    """p: run_id, reservation_id, tier, messages, system?, tools?, tool_choice?, output_schema?, step,
    max_tokens?, channel? ('answer'|'notes'|'output'), tenant_id?. -> {content, stop_reason, usage, cost_usd, text,
    parsed?, timing}. A system prompt gets the workspace block appended (see agent/workspace.py). `timing`: this
    call's duration, time to first stream event, model and token counts (an OTel GenAI `chat` span when tracing is
    on)."""
    from agentsearch import tracing
    from agentsearch.llm.routing import routing, stage_for

    step, channel = p.get("step", 0), p.get("channel", "answer")
    c, spec = choose(p)
    model = p.get("model") or c.model
    provider = "anthropic"
    if spec is not None and spec.endpoint in routing().endpoints:
        provider = routing().endpoints[spec.endpoint].provider
    with tracing.span(f"chat {model}", "client", **{
            "gen_ai.operation.name": "chat", "gen_ai.provider.name": provider, "gen_ai.system": provider,
            "gen_ai.request.model": model,
            "gen_ai.request.max_tokens": int(p.get("max_tokens") or c.max_tokens),
            "agentsearch.run_id": str(p.get("run_id")), "agentsearch.step": step, "agentsearch.channel": channel,
            "agentsearch.stage": stage_for(p), "agentsearch.tier": p.get("tier")}) as span:
        out = await _run_step(p, client_factory=client_factory, emit=emit, workspace=workspace)
        t, usage = out.get("timing") or {}, out.get("usage") or {}
        span.set_attributes({
            "gen_ai.response.model": t.get("model"), "gen_ai.response.finish_reasons": [out.get("stop_reason")],
            "gen_ai.usage.input_tokens": usage.get("input_tokens"),
            "gen_ai.usage.output_tokens": usage.get("output_tokens"),
            "gen_ai.usage.cache_read.input_tokens": usage.get("cache_read_input_tokens"),
            "gen_ai.usage.cache_creation.input_tokens": usage.get("cache_creation_input_tokens"),
            "agentsearch.ttft_ms": t.get("ttft_ms"), "agentsearch.cost_usd": out.get("cost_usd")})
        return out


def _trace_headers() -> dict[str, str]:
    """W3C trace context for the gateway call (its server span joins this trace); {} when tracing is off."""
    from agentsearch import tracing
    if not tracing.enabled():
        return {}
    try:
        from opentelemetry import propagate
        carrier: dict[str, str] = {}
        propagate.inject(carrier)
        return carrier
    except Exception:
        return {}


async def _run_step(p: dict[str, Any], *, client_factory: Callable[[str], Any] | None = None,
                    emit: Callable[..., Awaitable[int]] | None = None,
                    workspace: Callable[[dict[str, Any]], Awaitable[str]] | None = None) -> dict[str, Any]:
    import time

    import anthropic

    from agentsearch.llm.routing import stage_for

    t0 = time.perf_counter()
    emit = emit or _default_emit
    if p.get("system"):
        p = {**p, "system": with_workspace(p["system"], await (workspace or default_workspace)(p))}
    client = (client_factory or _default_client)(p["reservation_id"])
    req = build_request(p)
    headers = _trace_headers()
    if headers:
        req["extra_headers"] = headers
    step, channel = p.get("step", 0), p.get("channel", "answer")
    attempts = 0
    t_req = ttft = None
    while True:
        attempts += 1
        t_req = time.perf_counter()
        ttft = None
        try:
            async with client.beta.messages.stream(**req) as stream:
                async for ev in stream:
                    if ttft is None:
                        ttft = time.perf_counter()
                    if ev.type == "text":
                        await emit(p["run_id"], "delta", {"text": ev.text, "step": step, "channel": channel})
                    _heartbeat(step)
                final = await stream.get_final_message()
            break
        except ValueError as e:
            if not str(e).startswith(SDK_TOOL_JSON_ERROR):
                raise
            # Eager input streaming skips the server's validation of tool input, and the SDK raises mid-stream
            # when the model's tool JSON is malformed (seen on Sonnet 5.5, never on Opus). There is no tool_use_id
            # to answer, so re-issue the turn (bounded) with buffered tool input, which the server validates:
            # repeating the same eager request failed the same way (c05/c08 in eval 20261215T192316Z).
            log.warning("run %s step %s: unparseable streamed tool input (attempt %s, %s): %s", p.get("run_id"),
                        step, attempts, req.get("model"), str(e)[:2000])
            if attempts >= 3:
                raise LLMStepError("invalid_tool_json", "model emitted unparseable tool input three times") from e
            req = {**req, "tools": buffered_tools(req.get("tools"))}
            await emit(p["run_id"], "state", {"state": "step_retry", "step": step, "reason": "invalid_tool_json"})
        except anthropic.APIStatusError as e:
            body = getattr(e, "body", None) or {}
            etype = (body.get("error") or {}).get("type") if isinstance(body, dict) else None
            if e.status_code == 402 or etype == "budget_exhausted":
                # The gateway's /v1/messages only answers 402 when this run's own reservation (the tier's per-run
                # cost limit) is spent; workspace/user budgets are checked when the reservation is made.
                raise LLMStepError("run_limit_reached", "the run's per-run cost limit (tier reservation) is spent") from e
            retryable = e.status_code >= 500 or e.status_code in (408, 409, 429)
            raise LLMStepError(f"llm_http_{e.status_code}", str(e)[:500], retryable) from e
        except anthropic.APIConnectionError as e:
            raise LLMStepError("llm_unreachable", str(e)[:500], True) from e

    content = [block_to_json(b) for b in final.content]
    usage = final.usage.model_dump(mode="json", exclude_none=True) if final.usage else {}
    text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
    out = {"content": content, "stop_reason": final.stop_reason, "usage": usage,
           "cost_usd": price(usage, getattr(final, "model", None) or req.get("model"), req.get("model")),
           "text": text}
    if p.get("tools"):  # a gather step: what the final answer will cost, for the workflow's cost steering
        out["final_prices"] = final_prices(p["tier"])
    t_end = time.perf_counter()
    # per-call timing for the run's timing breakdown (agentsearch/timing.py): the workflow collects these and
    # agent_finalize stores them in the terminal event
    out["timing"] = {
        "step": step, "channel": channel, "ms": round((t_end - t0) * 1000, 1),
        "request_ms": round((t_end - t_req) * 1000, 1),
        "ttft_ms": round((ttft - t_req) * 1000, 1) if ttft is not None else None,
        "model": getattr(final, "model", None) or req.get("model"), "max_tokens": req.get("max_tokens"),
        "stage": stage_for(p),
        "stop_reason": final.stop_reason, "attempts": attempts,
        "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
        "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
    }
    if p.get("output_schema"):
        out["parsed"] = None
        out["valid"] = False
        if final.stop_reason not in ("refusal", "max_tokens"):
            try:
                parsed = json.loads(text)
                import jsonschema
                jsonschema.validate(parsed, p["output_schema"])
                out["parsed"], out["valid"] = parsed, True
            except Exception as e:
                out["invalid_reason"] = str(e)[:300]
    return out
