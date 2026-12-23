"use client";

import Link from "next/link";
import type { ReactNode } from "react";
import { ScopeGate, useMe } from "@/components/ScopeGate";
import type { Feature } from "@/lib/scopes";
import { API_URL, ApiError } from "@/lib/api";
import { useSession } from "@/lib/auth";
import { isSessionExpiredError, SESSION_EXPIRED_TEXT } from "@/lib/sso";
import { bindingBudget, failureText, useBudget } from "@/lib/budget";
import type { Confidence, RunError, Tier } from "@/lib/types";
import { TIERS } from "@/lib/types";
import { tierLine } from "@/lib/tiers";
import { runErrorText } from "@/lib/runErrors";

/**
 * A run or request failure in plain words (lib/runErrors.ts; budget_exhausted gets the budget wording). The raw code
 * stays out of the text and is kept in `data-code` for support. `onRetry` adds a Retry button for retryable codes.
 */
export function FailureNote({
  code,
  message,
  details,
  onRetry,
  retrying,
}: RunError & { details?: { scope?: string; remaining_usd?: number }; onRetry?: () => void; retrying?: boolean }) {
  const budget = useBudget();
  const special = code === "budget_exhausted" || code === "root_not_allowed";
  const info = runErrorText(code, message);
  const text = special ? failureText({ code, message }, bindingBudget(budget.data), details) : info.text;
  return (
    <div role="alert" data-code={code} className="flex items-center gap-3 rounded-md border border-bad/40 bg-bad/5 px-3 py-2 text-sm text-bad">
      <span className="flex-1">{text}</span>
      {onRetry && info.retryable && (
        <button type="button" className="btn shrink-0 px-2 py-1 text-xs" onClick={onRetry} disabled={retrying}>
          {retrying ? "Retrying…" : "Retry"}
        </button>
      )}
    </div>
  );
}

/** Shown instead of the generic error when the SSO session token expired. */
export function SessionExpiredNote() {
  return (
    <div role="alert" data-testid="session-expired" className="rounded-md border border-warn/40 bg-warn/5 px-3 py-2 text-sm">
      {SESSION_EXPIRED_TEXT}.{" "}
      <Link href="/signin" className="text-accent underline">
        Go to sign-in
      </Link>
    </div>
  );
}

export function ErrorNote({ error }: { error: unknown }) {
  if (!error) return null;
  if (isSessionExpiredError(error)) return <SessionExpiredNote />;
  const e = error as Error;
  if (e instanceof ApiError && (e.code === "budget_exhausted" || e.code === "root_not_allowed"))
    return <FailureNote code={e.code} message={e.message} details={e.details} />;
  const code = e instanceof ApiError ? `${e.status || "network"} ${e.code}` : null;
  return (
    <p role="alert" className="rounded-md border border-bad/40 bg-bad/5 px-3 py-2 text-sm text-bad">
      {code && <span className="mr-2 font-mono text-xs">{code}</span>}
      {e.message}
    </p>
  );
}

/** Gate a page on a signed-in session (cookie; state from GET /v1/auth/session). */
export function RequireKey({ children, feature }: { children: ReactNode; feature?: Feature }) {
  const session = useSession();
  const key = session.status === "signed_in";
  const me = useMe();
  const expired = session.status === "expired";
  if (session.status === "unknown") {
    if (session.unreachable)
      return (
        <div className="card p-6">
          <ErrorNote error={new ApiError(0, "network", `Cannot reach the API at ${API_URL}. Reload the page to try again.`)} />
        </div>
      );
    return null; // still asking the API whether this browser is signed in
  }
  if ((!key && expired) || isSessionExpiredError(me.error))
    return (
      <div className="card p-6">
        <SessionExpiredNote />
      </div>
    );
  if (!key)
    return (
      <div className="card p-6 text-sm">
        You are not signed in.{" "}
        <Link href="/signin" className="text-accent underline">
          Sign in
        </Link>{" "}
        to continue.
      </div>
    );
  if (feature) return <ScopeGate feature={feature} me={me.data}>{children}</ScopeGate>;
  return <>{children}</>;
}

export function PageTitle({ children, sub }: { children: ReactNode; sub?: ReactNode }) {
  return (
    <div className="mb-5">
      <h1 className="text-lg font-semibold tracking-tight">{children}</h1>
      {sub && <p className="text-sm text-muted">{sub}</p>}
    </div>
  );
}

export function Segmented<T extends string>({
  legend,
  name,
  options,
  value,
  onChange,
  disabled,
  describe,
}: {
  disabled?: Partial<Record<T, string>>;
  /** Tooltip text per option. */
  describe?: (o: T) => string;
  legend: string;
  name: string;
  options: readonly T[];
  value: T;
  onChange: (v: T) => void;
}) {
  return (
    <fieldset className="flex items-center gap-2">
      <legend className="sr-only">{legend}</legend>
      <span aria-hidden className="text-xs text-muted">
        {legend}
      </span>
      <div className="inline-flex rounded-md border border-border bg-surface p-0.5">
        {options.map((o) => {
          const why = disabled?.[o];
          return (
            <label
              key={o}
              title={why ?? describe?.(o)}
              className={`rounded px-2 py-0.5 text-xs has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-accent ${
                why ? "cursor-not-allowed text-muted/40 line-through" : "cursor-pointer"
              } ${value === o ? "bg-raised font-medium text-fg shadow-sm" : "text-muted"}`}
            >
              <input
                type="radio"
                className="sr-only"
                name={name}
                value={o}
                checked={value === o}
                disabled={!!why}
                onChange={() => onChange(o)}
              />
              {o}
            </label>
          );
        })}
      </div>
    </fieldset>
  );
}

export const TierSelect = (p: { value: Tier; onChange: (t: Tier) => void; name?: string; disabled?: Partial<Record<Tier, string>> }) => (
  <div>
    <Segmented
      legend="Tier"
      name={p.name ?? "tier"}
      options={TIERS}
      value={p.value}
      onChange={p.onChange}
      disabled={p.disabled}
      describe={(t) => tierLine(t)}
    />
    <p data-testid="tier-help" className="mt-1 text-[11px] leading-snug text-muted">
      <span className="font-medium text-fg">{p.value}</span> is for {tierLine(p.value)}.
    </p>
  </div>
);

const CONF: Record<Confidence, string> = {
  high: "border-ok/40 text-ok",
  medium: "border-warn/40 text-warn",
  low: "border-bad/40 text-bad",
};

export function ConfidenceBadge({ value }: { value: Confidence }) {
  return (
    <span className={`inline-flex rounded border px-1.5 py-px text-[11px] font-medium ${CONF[value] ?? ""}`}>
      {value}
    </span>
  );
}

export function RedactedNotice({ compact }: { compact?: boolean }) {
  return (
    <span
      role="note"
      className={`inline-flex items-center gap-1.5 rounded-md border border-dashed border-border bg-surface text-muted ${
        compact ? "px-1.5 py-0.5 text-xs" : "px-2.5 py-1.5 text-sm"
      }`}
    >
      <svg aria-hidden width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5">
        <rect x="3" y="7" width="10" height="7" rx="1.5" />
        <path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" />
      </svg>
      Hidden — your access to a source changed
    </span>
  );
}

export function StatusDot({ state }: { state: string }) {
  const tone =
    state === "completed"
      ? "bg-ok"
      : state === "failed"
        ? "bg-bad"
        : state === "cancelled"
          ? "bg-muted"
          : "bg-accent animate-pulse";
  return (
    <span className="inline-flex items-center gap-1.5 text-xs text-muted">
      <span aria-hidden className={`h-1.5 w-1.5 rounded-full ${tone}`} />
      {state}
    </span>
  );
}

/** A titled settings section. */
export function Section({ title, sub, children }: { title: string; sub?: string; children: ReactNode }) {
  return (
    <section aria-label={title}>
      <h2 className="font-semibold tracking-tight">{title}</h2>
      {sub && <p className="mb-3 text-sm text-muted">{sub}</p>}
      {!sub && <div className="mb-3" />}
      {children}
    </section>
  );
}
