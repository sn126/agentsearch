// Scope gating for service-account sessions (contract item 9) and shared audit/service-account helpers.

import type { Me, ServiceAccount } from "./types";

export type Feature = "chat" | "search" | "research" | "monitors" | "connectors" | "settings";

/** The scope each feature's routes require. Settings needs a human (service accounts cannot use /v1/tenant or /v1/keys). */
export const FEATURE_SCOPE: Record<Exclude<Feature, "settings">, string> = {
  chat: "chat",
  search: "search",
  research: "research",
  monitors: "monitors",
  connectors: "connectors:read",
};

export const isService = (me: Pick<Me, "kind"> | null | undefined) => me?.kind === "service";

export const hasScope = (scopes: string[] | undefined, scope: string) => !scopes || scopes.includes("*") || scopes.includes(scope);

/** True while `me` is unknown (render optimistically), for humans, and for service accounts holding the scope. */
export function canUse(me: Me | null | undefined, feature: Feature): boolean {
  // auditors hold no content or connector permission (docs/security.md §3): only settings and the admin console
  if (me?.role === "auditor") return feature === "settings";
  if (!me || !isService(me)) return true;
  if (feature === "settings") return false;
  return hasScope(me.scopes, FEATURE_SCOPE[feature]);
}

// ---------- service accounts ----------

export function normaliseServiceAccount(r: Record<string, unknown>): ServiceAccount {
  const email = String(r.email ?? "");
  return {
    id: String(r.id ?? r.user_id),
    name: String(r.name ?? r.display_name ?? email.split("@")[0]),
    email,
    groups: (r.groups as string[]) ?? [],
    scopes: (r.scopes as string[]) ?? ["*"],
    monthly_budget_usd: r.monthly_budget_usd === null || r.monthly_budget_usd === undefined ? null : Number(r.monthly_budget_usd),
    spent_usd: Number(r.spent_usd_this_month ?? r.spent_usd ?? r.spent_month_usd ?? 0),
    last_used_at: (r.last_used_at as string | null) ?? null,
    keys: Array.isArray(r.keys) ? (r.keys as { revoked_at?: string | null }[]).filter((k) => !k.revoked_at).length : Number(r.keys ?? r.key_count ?? 0),
    created_at: String(r.created_at ?? ""),
    key_list: Array.isArray(r.key_list) ? (r.key_list as ServiceAccount["key_list"]) : undefined,
  };
}

/** Scopes as the form sends them: `*` alone when chosen (it subsumes the rest); at least one is required. */
export function normaliseScopes(chosen: string[]): string[] {
  return chosen.includes("*") ? ["*"] : chosen;
}
