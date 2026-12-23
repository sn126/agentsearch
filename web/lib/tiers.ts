import type { Tier } from "./types";

/** One line per tier: what it is for, what it can cost at most and how deep it goes (limits mirror llm/tiers.py). */
export const TIER_HELP: Record<Tier, { use: string; cost: string; depth: string }> = {
  lite: { use: "quick lookups", cost: "up to $0.05", depth: "3 steps, 8 sources, about 1 minute" },
  base: { use: "everyday questions", cost: "up to $0.25", depth: "6 steps, 16 sources, about 3 minutes" },
  core: { use: "questions across many documents", cost: "up to $1", depth: "10 steps, 32 sources, about 10 minutes" },
  pro: { use: "thorough research", cost: "up to $4", depth: "20 steps, 64 sources, deepest retrieval, up to 30 minutes" },
};

export const tierLine = (t: Tier) => `${TIER_HELP[t].use}: ${TIER_HELP[t].cost}, ${TIER_HELP[t].depth}`;

/** The tier to continue with after a run hit its limits: the next one up (pro stays pro). */
export function nextTier(t: Tier | undefined): Tier {
  const order: Tier[] = ["lite", "base", "core", "pro"];
  const i = order.indexOf(t ?? "base");
  return order[Math.min(order.length - 1, Math.max(0, i) + 1)];
}

/** The follow-up "Continue with more sources" sends in the same session. */
export const CONTINUE_MESSAGE =
  "Continue: read the documents you could not read before (the ones you named as not read), then update the answer.";
