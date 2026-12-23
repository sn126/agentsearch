"""Model capability descriptors and capability tiers.

A `ModelSpec` says what a configured model can do (tool calling, structured output, context, output cap, thinking
and effort support, request rules) and what it costs (`price`, or None for an unpriced private model). Known
defaults cover the Claude models in use; every other model is described in the models config file
(`llm/routing.py`) and measured by `agentsearch model doctor` (`llm/doctor.py`).

Capability tiers, weakest to strongest:
  T0  no usable LLM (structured search mode only)
  T3  small open models: classify, extract, resolve; never the planner
  T2  strong open models (about 30 B dense or a large MoE): every stage, including the planner
  T1  frontier API models: every stage
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

M = Decimal(1_000_000)

Tier = Literal["T0", "T1", "T2", "T3"]
TIER_RANK: dict[str, int] = {"T0": 0, "T3": 1, "T2": 2, "T1": 3}  # higher = more capable
StructuredMode = Literal["strict_schema", "grammar", "json_mode", "none"]
STRUCTURED_MODES = ("strict_schema", "grammar", "json_mode", "none")


def tier_at_least(tier: str, floor: str) -> bool:
    return TIER_RANK.get(tier, 0) >= TIER_RANK[floor]


def weaker(a: str, b: str) -> str:
    return a if TIER_RANK.get(a, 0) <= TIER_RANK.get(b, 0) else b


@dataclass(frozen=True)
class Price:
    """USD per million tokens. For a private model this may be an internal chargeback rate."""
    input: Decimal
    output: Decimal
    cache_read: Decimal
    cache_write: Decimal  # 1.25x input (5 minute ephemeral) unless configured

    @classmethod
    def of(cls, input: Any, output: Any, cache_read: Any = None, cache_write: Any = None) -> Price:
        i = Decimal(str(input))
        return cls(i, Decimal(str(output)), Decimal(str(cache_read)) if cache_read is not None else i,
                   Decimal(str(cache_write)) if cache_write is not None else i * Decimal("1.25"))


@dataclass(frozen=True)
class ModelSpec:
    name: str  # the id callers put in `model`
    endpoint: str = "anthropic"  # key of an Endpoint in the routing config
    upstream: str | None = None  # id sent upstream when it differs (Bedrock `anthropic.claude-...`, Azure deployment)
    model_class: Literal["frontier", "open"] = "frontier"
    params_b: float | None = None  # parameter count in billions (open models; caps the tier)
    tool_calling: Literal["native", "none"] = "native"
    parallel_tools: bool = True
    structured_output: StructuredMode = "strict_schema"
    context_tokens: int = 200_000
    max_output_tokens: int = 16_000
    thinking: Literal["adaptive", "none"] = "none"  # adaptive thinking available
    thinking_disable: bool = True  # `thinking: {type: disabled}` accepted
    effort: bool = False  # output_config.effort accepted (Anthropic) / reasoning_effort sent (openai_compat)
    effort_param: str | None = None  # openai_compat: request field effort maps to, e.g. "reasoning_effort"
    forced_tool_choice: bool = True  # tool_choice any / tool accepted
    sampling_params: bool = True  # temperature / top_p / top_k accepted
    server_fallbacks: bool = False  # Anthropic server-side refusal fallbacks (`fallbacks`, beta header)
    prompt_cache: bool = False
    price: Price | None = None  # None: unpriced (metered in tokens only)
    tier: Tier = "T2"  # declared tier; a doctor measurement can only lower it
    residency: str | None = None
    max_tokens_param: str = "max_tokens"  # openai_compat: "max_completion_tokens" for OpenAI reasoning models
    extra: dict[str, Any] = field(default_factory=dict)  # openai_compat: extra body fields sent on every call

    @property
    def upstream_id(self) -> str:
        return self.upstream or self.name

    @property
    def priced(self) -> bool:
        return self.price is not None

    def cost_usd(self, usage: dict | None) -> Decimal:
        return cost_for_price(self.price, usage)

    def with_(self, **kw: Any) -> ModelSpec:
        return replace(self, **kw)


def cost_for_price(price: Price | None, usage: dict | None) -> Decimal:
    if price is None:
        return Decimal(0)
    u = usage or {}
    g = lambda k: Decimal(int(u.get(k) or 0))
    total = (g("input_tokens") * price.input + g("output_tokens") * price.output
             + g("cache_read_input_tokens") * price.cache_read
             + g("cache_creation_input_tokens") * price.cache_write) / M
    return total.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _claude(name: str, price: Price, **kw: Any) -> ModelSpec:
    base = dict(name=name, endpoint="anthropic", model_class="frontier", tool_calling="native", parallel_tools=True,
                structured_output="strict_schema", context_tokens=1_000_000, max_output_tokens=128_000,
                thinking="adaptive", thinking_disable=False, effort=True, forced_tool_choice=False,
                sampling_params=False, server_fallbacks=True, prompt_cache=True, price=price, tier="T1")
    base.update(kw)
    return ModelSpec(**base)


# Claude models in use (claude-api skill facts, cached 2026-11-03). Opus 5.5 / Sonnet 5.5: thinking cannot be
# disabled, no forced tool_choice, no sampling params, server-side fallbacks ("default" form). Haiku 5.5: forced
# tool_choice and disabled thinking (at effort high or below) accepted, no server-side fallback. Older ids are here
# so a server-side fallback answered by them is priced right.
KNOWN_MODELS: dict[str, ModelSpec] = {s.name: s for s in [
    _claude("claude-opus-5-5", Price.of("4", "20", "0.20")),
    _claude("claude-sonnet-5-5", Price.of("2", "10", "0.10")),
    _claude("claude-haiku-5-5", Price.of("0.10", "0.50", "0.01"), forced_tool_choice=True, thinking_disable=True,
            server_fallbacks=False),
    _claude("claude-opus-5", Price.of("5", "25", "0.50")),
    _claude("claude-opus-4-8", Price.of("5", "25", "0.50")),
    _claude("claude-sonnet-5", Price.of("2", "10", "0.20"), forced_tool_choice=True, thinking_disable=True),
]}


def claude_family(model: str | None) -> ModelSpec | None:
    """Descriptor for an unlisted Claude id (dated/aliased variants): its family's current model, else None."""
    m = (model or "").lower()
    if "claude" not in m:
        return None
    for key, fam in (("haiku", "claude-haiku-5-5"), ("sonnet", "claude-sonnet-5-5"), ("opus", "claude-opus-5-5"),
                     ("fable", "claude-opus-5-5"), ("mythos", "claude-opus-5-5")):
        if key in m:
            return KNOWN_MODELS[fam].with_(name=model or fam)
    return KNOWN_MODELS["claude-opus-5-5"].with_(name=model or "claude-opus-5-5")


# ---------------------------------------------------------------- tier classification


@dataclass
class ProbeResults:
    """What `model doctor` measured. None = not probed."""
    text: bool | None = None
    tool_round_trip: bool | None = None
    agent_tool_call: bool | None = None  # the agent's own `search` schema, input validated
    parallel_tools: bool | None = None
    structured: bool | None = None
    structured_mode: str | None = None  # the mode that worked
    context_tokens: int | None = None
    notes: list[str] = field(default_factory=list)


def class_ceiling(model_class: str, params_b: float | None) -> str:
    """The highest tier a model's class allows: frontier → T1; open ≥ 20 B or unknown size → T2; small → T3."""
    if model_class == "frontier":
        return "T1"
    if params_b is not None and params_b < 20:
        return "T3"
    return "T2"


def classify(probes: ProbeResults, model_class: str, params_b: float | None,
             context_tokens: int) -> tuple[str, list[str]]:
    """-> (tier, reasons). The probe ceiling is the most a model showed it can do; the class ceiling caps it."""
    why: list[str] = []
    if not probes.text:
        return "T0", ["plain text call failed"]
    if not probes.structured:
        return "T0", ["no usable structured output (schema-valid JSON), so not even extraction can run"]
    ceiling = "T3"
    if not probes.tool_round_trip or probes.agent_tool_call is False:
        why.append("tool round trip failed: classify/extract only (T3)")
    elif context_tokens < 32_000:
        why.append(f"context {context_tokens} < 32K tokens: too small for the tool loop (T3)")
    else:
        ceiling = "T2"
        if probes.parallel_tools and context_tokens >= 200_000:
            ceiling = "T1"
        else:
            why.append("no parallel tool calls or context < 200K: T2 at most")
    cap = class_ceiling(model_class, params_b)
    tier = weaker(ceiling, cap)
    if tier != ceiling:
        why.append(f"class ceiling {cap} ({model_class}"
                   + (f", {params_b:g} B params" if params_b is not None else "") + ")")
    return tier, why
