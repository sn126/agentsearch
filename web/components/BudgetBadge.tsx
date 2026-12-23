"use client";

import { bindingBudget, usd, usdShort, useBudget } from "@/lib/budget";

export function BudgetBadge() {
  const q = useBudget();
  if (q.isPending) return <span className="chip">budget …</span>;
  if (q.isError) return <span className="chip" title={(q.error as Error).message}>budget n/a</span>;
  const eff = bindingBudget(q.data);
  if (!eff || eff.limit_usd === null || eff.limit_usd === undefined)
    return <span className="chip" title="No budget limit applies">budget: unlimited</span>;
  const limit = Number(eff.limit_usd);
  const used = Number(eff.spent_usd) + Number(eff.reserved_usd ?? 0);
  const remaining = eff.remaining_usd ?? limit - used;
  const ratio = limit > 0 ? used / limit : 1;
  const tone = ratio >= 0.9 ? "text-bad" : ratio >= 0.7 ? "text-warn" : "text-muted";
  const scope = eff.scope.startsWith("user") ? "your personal budget" : "the workspace budget";
  const detail = `${usd(Number(eff.spent_usd))} spent, ${usd(Number(eff.reserved_usd ?? 0))} reserved of ${usd(limit)} this month (${scope}; the lowest remaining scope applies)`;
  return (
    <span className={`chip ${tone}`} title={detail} aria-label={`Budget: ${usd(Math.max(0, remaining))} of ${usd(limit)} left this month (${scope})`}>
      {usd(Math.max(0, remaining))} of {usdShort(limit)} left
    </span>
  );
}
