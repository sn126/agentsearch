"use client";

// Small presentational pieces shared by the admin console screens (same tokens and classes as the rest of the app).

import type { ReactNode } from "react";
import { sourceHref, type Tone } from "@/lib/admin";

const TONE_CHIP: Record<Tone, string> = {
  ok: "border-ok/40 text-ok",
  warn: "border-warn/40 text-warn",
  bad: "border-bad/40 text-bad",
  muted: "",
  accent: "border-accent/40 text-accent",
};

export const TONE_TEXT: Record<Tone, string> = {
  ok: "text-ok",
  warn: "text-warn",
  bad: "text-bad",
  muted: "",
  accent: "text-accent",
};

const TONE_BAR: Record<Tone, string> = {
  ok: "bg-ok",
  warn: "bg-warn",
  bad: "bg-bad",
  muted: "bg-muted",
  accent: "bg-accent",
};

/** A `.chip` in a status colour. */
export function Badge({ tone = "muted", children, title }: { tone?: Tone; children: ReactNode; title?: string }) {
  return (
    <span className={`chip whitespace-nowrap ${TONE_CHIP[tone]}`} title={title}>
      {children}
    </span>
  );
}

export function Loading({ what = "Loading…" }: { what?: string }) {
  return (
    <p role="status" className="text-sm text-muted">
      {what}
    </p>
  );
}

/** Empty state: what is missing and what to do next. */
export function Empty({ children }: { children: ReactNode }) {
  return <div className="card p-4 text-sm text-muted">{children}</div>;
}

/** A number tile for summary rows. */
export function Tile({ label, value, sub, tone }: { label: string; value: ReactNode; sub?: ReactNode; tone?: Tone }) {
  return (
    <div className="card px-3 py-2.5">
      <div className="text-xs text-muted">{label}</div>
      <div className={`text-xl font-semibold tabular-nums tracking-tight ${tone ? TONE_TEXT[tone] : ""}`}>{value}</div>
      {sub && <div className="text-xs text-muted">{sub}</div>}
    </div>
  );
}

export function Tiles({ children, label }: { children: ReactNode; label: string }) {
  return (
    <div role="group" aria-label={label} className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
      {children}
    </div>
  );
}

/** A thin horizontal bar; decorative (the number sits next to it). */
export function Bar({ value, max, tone = "accent", className = "w-24" }: { value: number; max: number; tone?: Tone; className?: string }) {
  const w = max > 0 ? Math.max(0, Math.min(1, value / max)) : 0;
  return (
    <span aria-hidden className={`inline-block h-1.5 overflow-hidden rounded-full bg-surface align-middle ring-1 ring-border ${className}`}>
      <span className={`block h-full ${TONE_BAR[tone]}`} style={{ width: `${w * 100}%` }} />
    </span>
  );
}

/** Table header cell with the app's styling. */
export function Th({ children, right, className = "" }: { children?: ReactNode; right?: boolean; className?: string }) {
  return (
    <th scope="col" className={`px-3 py-2 font-medium ${right ? "text-right" : ""} ${className}`}>
      {children}
    </th>
  );
}

/** A table inside a card with a caption for screen readers. */
export function DataTable({ caption, head, children, visibleCaption }: { caption: string; head: ReactNode; children: ReactNode; visibleCaption?: boolean }) {
  return (
    <div className="card overflow-x-auto">
      <table className="w-full text-sm">
        <caption className={visibleCaption ? "px-3 pt-2.5 text-left text-xs font-medium text-muted" : "sr-only"}>{caption}</caption>
        <thead className="text-left text-xs text-muted">
          <tr>{head}</tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  );
}

/**
 * A link to the document in its source system. Only absolute http(s) URLs become links (new tab, no referrer,
 * nofollow); the URL is always shown as text so the admin sees where it goes. Anything else is plain text.
 */
export function SourceLink({ uri, label = "Open in source" }: { uri: string | null | undefined; label?: string }) {
  if (!uri) return null;
  const href = sourceHref(uri);
  if (!href)
    return (
      <span data-source-link="inert" className="block truncate text-xs text-muted" title={`Not a web link, shown as text: ${uri}`}>
        {uri}
      </span>
    );
  return (
    <span data-source-link="external" className="flex min-w-0 max-w-full items-baseline gap-1.5 text-xs">
      <a href={href} target="_blank" rel="noopener noreferrer nofollow" className="shrink-0 text-accent underline underline-offset-2">
        {label}
        <span className="sr-only"> (opens in a new tab)</span>
      </a>
      <span className="min-w-0 truncate text-muted" title={href}>
        {href}
      </span>
    </span>
  );
}

/** Inline "are you sure" with the app's danger styling. */
export function ConfirmInline({
  text,
  yes,
  busy,
  busyLabel,
  onYes,
  onCancel,
  label,
}: {
  text: ReactNode;
  yes: string;
  busy?: boolean;
  busyLabel?: string;
  onYes: () => void;
  onCancel: () => void;
  label: string;
}) {
  return (
    <span className="inline-flex flex-wrap items-center justify-end gap-2" role="group" aria-label={label}>
      <span className="text-xs text-bad">{text}</span>
      <button type="button" className="btn btn-danger" onClick={onYes} disabled={busy}>
        {busy ? (busyLabel ?? "Working…") : yes}
      </button>
      <button type="button" className="btn" onClick={onCancel}>
        Cancel
      </button>
    </span>
  );
}

/** Previous / Next for offset pagination. */
export function OffsetPager({
  offset,
  limit,
  next,
  total,
  onChange,
  label,
}: {
  offset: number;
  limit: number;
  next: number | null;
  total?: number;
  onChange: (offset: number) => void;
  label: string;
}) {
  if (offset === 0 && next === null) return null;
  const end = total !== undefined ? Math.min(total, offset + limit) : null;
  return (
    <nav aria-label={label} className="mt-3 flex items-center gap-3 text-sm">
      <button type="button" className="btn" disabled={offset === 0} onClick={() => onChange(Math.max(0, offset - limit))}>
        Previous
      </button>
      <span className="text-xs text-muted">
        {end !== null ? `${offset + 1}–${end} of ${total}` : `From ${offset + 1}`}
      </span>
      <button type="button" className="btn" disabled={next === null} onClick={() => next !== null && onChange(next)}>
        Next
      </button>
    </nav>
  );
}

/** Callout box for explanations at the top of a screen. */
export function Note({ children, tone = "muted" }: { children: ReactNode; tone?: Tone }) {
  const cls =
    tone === "warn"
      ? "border-warn/40 bg-warn/5"
      : tone === "bad"
        ? "border-bad/40 bg-bad/5"
        : tone === "ok"
          ? "border-ok/40 bg-ok/5"
          : "border-border bg-surface";
  return <div className={`rounded-md border px-3 py-2 text-sm ${cls}`}>{children}</div>;
}
