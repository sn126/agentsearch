import { useQuery } from "@tanstack/react-query";
import { api } from "./api";
import { useSessionKey } from "./auth";
import type { Onboarding } from "./types";

export interface Step {
  id: "connect" | "sync" | "ask" | "invite";
  done: boolean;
  /** Not applicable to this role (members have no invite step). */
  hidden?: boolean;
}

export function onboardingSteps(o: Onboarding): Step[] {
  const admin = o.role === "admin";
  const synced = o.has_documents && o.first_sync_status !== "running";
  return [
    { id: "connect", done: o.has_connector },
    { id: "sync", done: o.has_connector && synced },
    { id: "ask", done: o.has_asked },
    { id: "invite", done: o.members > 1, hidden: !admin },
  ];
}

/** Shown while the workspace lacks a connector or documents, and until the user dismisses it (on the server, or
 * in this browser as a fallback when the server did not record it). */
export function showChecklist(o: Onboarding, dismissedHere = false): boolean {
  return !o.has_connector || !o.has_documents || !(o.dismissed || dismissedHere);
}

const dismissKey = (workspace: string) => `agentsearch.onboardingDismissed.${workspace}`;

/** Dismissal remembered in this browser, per workspace and user ("<tenant_id>:<user_id>"). */
export function dismissedLocally(workspace: string | null | undefined): boolean {
  if (!workspace || typeof window === "undefined") return false;
  try {
    return window.localStorage.getItem(dismissKey(workspace)) === "1";
  } catch {
    return false;
  }
}

export function rememberDismissed(workspace: string | null | undefined): void {
  if (!workspace || typeof window === "undefined") return;
  try {
    window.localStorage.setItem(dismissKey(workspace), "1");
  } catch {
    /* storage unavailable: the server copy still applies */
  }
}

/** The first three steps are the setup; the invite step is optional. */
export const canDismiss = (o: Onboarding) => onboardingSteps(o).filter((s) => s.id !== "invite").every((s) => s.done);

/**
 * A generic, useful first question. Contract-like titles get a contracts question, invoice-like titles an invoices
 * question; anything else a question about recent documents. Null when nothing is indexed.
 */
export function exampleQuestion(titles: string[]): string | null {
  const ts = titles.map((t) => t.trim().toLowerCase()).filter(Boolean);
  if (!ts.length) return null;
  const has = (re: RegExp) => ts.some((t) => re.test(t));
  if (has(/\b(contract|agreement|nda|msa|sow|order form|terms)\b/)) return "What are our most recent contracts and who are they with?";
  if (has(/\b(invoice|receipt|bill|purchase order)s?\b/)) return "Which invoices came in most recently, from whom and for how much?";
  return "What are our most recent documents about, and what do they decide?";
}

export function useOnboarding() {
  const key = useSessionKey();
  return useQuery({
    queryKey: ["onboarding", key],
    queryFn: api.onboarding,
    enabled: !!key,
    // live sync status: poll while a sync runs or documents have not appeared yet
    refetchInterval: (q) => (q.state.data && (q.state.data.first_sync_status === "running" || (q.state.data.has_connector && !q.state.data.has_documents)) ? 4000 : false),
  });
}
