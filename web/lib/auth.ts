"use client";

// Browser sign-in state. The credential is an HttpOnly `as_session` cookie set by the API:
// JavaScript never sees it, and nothing here writes a token to localStorage or sessionStorage. What the
// page keeps is only *state* (signed in / out / expired / unknown) and the CSRF token, in memory.
// The network side (GET/POST /v1/auth/session, sign-out, CSRF retry) lives in lib/api.ts.

import { useSyncExternalStore } from "react";

export type SessionStatus = "unknown" | "signed_in" | "signed_out" | "expired";

export interface SessionState {
  status: SessionStatus;
  /** X-CSRF-Token for unsafe requests; null until GET /v1/auth/session answered. Memory only. */
  csrf: string | null;
  via: "key" | "sso" | "google" | null;
  expiresAt: string | null;
  /** Bumped on every sign-in: an opaque per-session id for query keys (not a secret). */
  epoch: number;
  /** The last session check failed to reach the API (status stays as it was). */
  unreachable: boolean;
}

const INITIAL: SessionState = { status: "unknown", csrf: null, via: null, expiresAt: null, epoch: 0, unreachable: false };
let state: SessionState = INITIAL;
const listeners = new Set<() => void>();

function set(next: Partial<SessionState>) {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}

export const getSession = (): SessionState => state;
export const getCsrf = (): string | null => state.csrf;

/** The API confirmed a session (GET or POST /v1/auth/session). A new sign-in gets a new epoch. */
export function setSignedIn(v: { csrf_token: string; via?: string | null; expires_at?: string | null }, fresh = false): void {
  const via = v.via === "sso" || v.via === "google" || v.via === "key" ? v.via : null;
  set({
    status: "signed_in",
    csrf: v.csrf_token,
    via,
    expiresAt: v.expires_at ?? null,
    epoch: fresh || state.status !== "signed_in" ? state.epoch + 1 : state.epoch,
    unreachable: false,
  });
}

export function setSignedOut(): void {
  set({ status: "signed_out", csrf: null, via: null, expiresAt: null, unreachable: false });
}

/** The API answered 401 session_expired: show the expired notice until the next sign-in. */
export function markSessionExpired(): void {
  if (state.status === "expired") return;
  set({ status: "expired", csrf: null, via: null, expiresAt: null, unreachable: false });
}

export function markUnreachable(): void {
  set({ unreachable: true });
}

/** Leave the "expired" state for plain "signed out" (the sign-in page after the user acknowledged it). */
export function clearSessionExpired(): void {
  if (state.status === "expired") setSignedOut();
}

export const isSessionExpired = (): boolean => state.status === "expired";

/** Tests only: back to the initial "unknown" state. */
export function resetSessionForTests(): void {
  state = INITIAL;
  listeners.forEach((l) => l());
}

function subscribe(cb: () => void) {
  listeners.add(cb);
  return () => {
    listeners.delete(cb);
  };
}

const SERVER_STATE = INITIAL;

export function useSession(): SessionState {
  return useSyncExternalStore(subscribe, getSession, () => SERVER_STATE);
}

export function useSessionStatus(): SessionStatus {
  return useSession().status;
}

/**
 * An opaque, non-secret id of the current sign-in ("s3"), or null when not signed in. Use it in query keys
 * (so one user's cache never serves another's) and as `enabled: !!sessionKey`.
 */
export function useSessionKey(): string | null {
  const s = useSession();
  return s.status === "signed_in" ? `s${s.epoch}` : null;
}

/** True after the session expired (until the next sign-in). */
export function useSessionExpired(): boolean {
  return useSession().status === "expired";
}

/** True once mounted in the browser. */
export function useHydrated(): boolean {
  return useSyncExternalStore(
    () => () => {},
    () => true,
    () => false,
  );
}
