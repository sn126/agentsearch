"use client";

// LEGACY MIGRATION (Dec 2026). Before the session cookie, the web app kept the API key or SSO
// session token in localStorage "agentsearch.apiKey". On load we exchange such a leftover once for a cookie
// session, so nobody has to sign in again, and then delete it.
// REMOVAL: delete this file and its one call in lib/session.ts once every browser that used the old build has
// loaded the new one (e.g. after the first quarter of 2027); nothing else depends on it.

import { signInWithKey, type KeySignIn } from "./api";

export const LEGACY_KEY = "agentsearch.apiKey";
export const LEGACY_EXPIRED_KEY = "agentsearch.sessionExpired";

export type LegacyOutcome = "none" | "migrated" | "invalid" | "kept";

function storage(kind: "localStorage" | "sessionStorage"): Storage | null {
  try {
    return typeof window !== "undefined" ? (window[kind] ?? null) : null;
  } catch {
    return null; // storage disabled
  }
}

/**
 * Exchange a legacy stored key for a session cookie. 200: remove it (signed in). 401: remove it (the normal
 * sign-in shows). Network error: keep it for the next load.
 */
export async function migrateLegacyKey(exchange: (key: string) => Promise<KeySignIn> = signInWithKey): Promise<LegacyOutcome> {
  const ls = storage("localStorage");
  const key = ls?.getItem(LEGACY_KEY);
  if (!ls || !key) return "none";
  const r = await exchange(key);
  if (r === "network") return "kept";
  ls.removeItem(LEGACY_KEY);
  storage("sessionStorage")?.removeItem(LEGACY_EXPIRED_KEY);
  return r === "ok" ? "migrated" : "invalid";
}
