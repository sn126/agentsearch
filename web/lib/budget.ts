// Budget helpers: failure wording (contract item 3) and tier affordability.

import { useQuery } from "@tanstack/react-query";
import { api } from "./api";
import { useSessionKey } from "./auth";
import type { BudgetEffective, BudgetInfo, BudgetRow, RunError, Tier } from "./types";
import { TIERS } from "./types";

export const usd = (n: number) => `$${Number(n).toFixed(2)}`;
/** `$10` for whole amounts, `$7.40` otherwise. */
export const usdShort = (n: number) => (Number.isInteger(Number(n)) ? `$${Number(n)}` : usd(n));

export function useBudget() {
  const key = useSessionKey();
  return useQuery({ queryKey: ["budget", key], queryFn: api.budget, refetchInterval: 30_000, enabled: !!key });
}

/** The binding scope: `effective` from the API, else the row with the least remaining headroom. */
export function bindingBudget(b: BudgetInfo | undefined): BudgetEffective | null {
  if (!b) return null;
  if (b.effective) return b.effective;
  let best: BudgetEffective | null = null;
  for (const r of b.rows as BudgetRow[]) {
    if (r.limit_usd === null || r.limit_usd === undefined) continue;
    const spent = Number(r.spent_usd);
    const reserved = Number(r.reserved_usd ?? 0);
    const remaining = Number(r.limit_usd) - spent - reserved;
    if (!best || remaining < (best.remaining_usd ?? Infinity))
      best = { scope: r.scope, limit_usd: Number(r.limit_usd), spent_usd: spent, reserved_usd: reserved, remaining_usd: remaining };
  }
  return best;
}

/** Tiers the budget can cover; all of them when the backend says nothing (unlimited / older backend). */
export const affordableTiers = (b: BudgetInfo | undefined): readonly Tier[] => b?.affordable_tiers ?? TIERS;

/** Map of tier -> reason it is disabled, for the tier pickers. */
export function disabledTiers(b: BudgetInfo | undefined): Partial<Record<Tier, string>> {
  const ok = affordableTiers(b);
  const eff = bindingBudget(b);
  const left = eff?.remaining_usd !== null && eff?.remaining_usd !== undefined ? ` (${usd(Math.max(0, eff.remaining_usd))} left)` : "";
  const out: Partial<Record<Tier, string>> = {};
  for (const t of TIERS) if (!ok.includes(t)) out[t] = `Not enough budget for the ${t} tier${left}. Pick a cheaper tier or ask an admin to raise the budget.`;
  return out;
}

/** Keep the chosen tier if affordable; otherwise the most expensive affordable tier below it, else the cheapest affordable. */
export function pickTier(want: Tier, b: BudgetInfo | undefined): Tier {
  const ok = affordableTiers(b);
  if (ok.includes(want)) return want;
  for (let i = TIERS.indexOf(want) - 1; i >= 0; i--) if (ok.includes(TIERS[i])) return TIERS[i];
  return ok[0] ?? want;
}

const scopeNoun = (scope: string | undefined) => (scope && scope.startsWith("user") ? "You have" : "Your workspace has");

/** Human text for a run failure or a 402. Specific for budget_exhausted; the API message otherwise. */
export function failureText(err: Pick<RunError, "code" | "message">, eff: BudgetEffective | null, details?: { scope?: string; remaining_usd?: number }): string {
  if (err.code === "root_not_allowed")
    return "This connector's folder is not under an approved root. Use your workspace folder or ask the operator to approve it.";
  if (err.code !== "budget_exhausted") return err.message || "The run failed.";
  const scope = details?.scope ?? eff?.scope;
  const limit = eff?.limit_usd;
  const remaining = details?.remaining_usd ?? eff?.remaining_usd;
  const head =
    limit !== null && limit !== undefined
      ? `${scopeNoun(scope)} used its ${usdShort(limit)} budget for this month.`
      : `${scopeNoun(scope)} used its budget for this month.`;
  const tail = remaining !== null && remaining !== undefined ? ` ${usd(Math.max(0, remaining))} remains${limit ? ` of ${usdShort(limit)}` : ""}.` : "";
  return `${head} Ask an admin to raise it.${tail}`;
}
