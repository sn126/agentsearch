"""Tier = budget envelope. Shared constant."""
from dataclasses import dataclass


@dataclass(frozen=True)
class TierSpec:
    name: str
    max_steps: int
    max_sources: int
    max_cost_usd: float
    wall_s: int
    effort: str
    search_mode: str
    # Token cap per run (input + output, all calls), enforced by the gateway for unpriced models, where the dollar
    # reservation cannot bound a run. Priced models stay bounded by max_cost_usd.
    max_run_tokens: int = 0


TIERS: dict[str, TierSpec] = {
    "lite": TierSpec("lite", 3, 8, 0.05, 60, "low", "fast", 150_000),
    "base": TierSpec("base", 6, 16, 0.25, 180, "medium", "balanced", 500_000),
    "core": TierSpec("core", 10, 32, 1.00, 600, "high", "balanced", 1_500_000),
    "pro": TierSpec("pro", 20, 64, 4.00, 1800, "high", "deep", 6_000_000),
}
ORDER = ["lite", "base", "core", "pro"]


def next_tier(name: str) -> str | None:
    i = ORDER.index(name)
    return ORDER[i + 1] if i + 1 < len(ORDER) else None
