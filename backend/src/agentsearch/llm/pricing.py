"""Usage -> cost, from the model descriptors (llm/capabilities.py, llm/routing.py), not constants here.

A model without a configured price is *unpriced*: it costs $0 and is bounded by token budgets instead (the tier's
max_run_tokens, enforced by the gateway). An unlisted Claude id is priced as its family's current model.
"""
import json
from decimal import Decimal

from agentsearch.llm.capabilities import M, ModelSpec, Price

MIN_AFFORDABLE_OUTPUT = 256
UNPRICED_DEFAULT_OUTPUT = 8192


def spec_for(model: str | None, requested: str | None = None) -> ModelSpec | None:
    """Descriptor for the model that answered, else for the model that was asked for (a server-side fallback may
    answer with a model the config does not list)."""
    from agentsearch.llm.routing import routing

    r = routing()
    return r.spec(model) or r.spec(requested)


def price_for(model: str | None, requested: str | None = None) -> Price | None:
    s = spec_for(model, requested)
    return s.price if s else None


def cost_usd(model: str | None, usage: dict, requested: str | None = None) -> Decimal:
    s = spec_for(model, requested)
    return s.cost_usd(usage) if s else Decimal(0)


def affordable_max_tokens(model: str | None, remaining_usd: Decimal, request_body: dict) -> int:
    """Largest max_tokens the remaining reservation can pay for, so one call cannot overshoot it.

    Input tokens are estimated from the request size (about 4 bytes per token, rounded up), priced at the
    uncached input rate. That over-estimates cost when the prompt hits the cache, which errs on the safe side.
    Unpriced models: the model's output cap (token budgets bound them, not dollars)."""
    s = spec_for(model)
    if s is None or s.price is None:
        return s.max_output_tokens if s else UNPRICED_DEFAULT_OUTPUT
    p = s.price
    est_input_tokens = Decimal(len(json.dumps(request_body, separators=(",", ":"))) // 4 + 1)
    left = remaining_usd - est_input_tokens * p.input / M
    if left <= 0:
        return 0
    return int(left * M / p.output)
