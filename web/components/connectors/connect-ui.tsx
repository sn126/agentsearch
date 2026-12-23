"use client";

// Small building blocks of the connect flow: links that open in a new tab, numbered steps with copy buttons,
// the "Where do I get this?" panel and the diagnostics checklist.

import type { ReactNode } from "react";
import { CopyButton } from "@/components/SecretOnce";
import { checklistState, checklistSummary, safeUrl, STATUS_TEXT, stepView, UNRESOLVED_NOTE, type Lookup } from "@/lib/connect";
import type { Diagnostic, DiagnosticStatus, ManifestField, ManifestStep } from "@/lib/types";

/** A link that leaves the app: always a new tab, and says so to screen readers. */
export function ExternalLink({ href, children, className = "text-accent underline underline-offset-2" }: { href: string; children: ReactNode; className?: string }) {
  const url = safeUrl(href);
  if (!url) return <span>{children}</span>;
  return (
    <a href={url} target="_blank" rel="noopener noreferrer" className={className}>
      {children}
      <span aria-hidden> ↗</span>
      <span className="sr-only"> (opens in a new tab)</span>
    </a>
  );
}

/** "Open Google Cloud console" rather than a bare "Open". */
export function linkLabel(url: string): string {
  try {
    const host = new URL(url).hostname;
    if (host === "console.cloud.google.com") return "Open Google Cloud console";
    if (host === "admin.google.com") return "Open Google Admin console";
    if (host.endsWith("cloud.google.com")) return "Read Google's guide";
    return `Open ${host}`;
  } catch {
    return "Open link";
  }
}

/** A value to paste somewhere else, with a labelled copy button. */
export function CopyValue({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <code className="min-w-0 flex-1 break-all rounded border border-border bg-surface px-2 py-1 font-mono text-xs" aria-label={label}>
        {value}
      </code>
      <CopyButton value={value} ariaLabel={`Copy ${label}`} />
    </div>
  );
}

/** Numbered steps; placeholders resolve through `lookup`, unresolved steps keep their text and say why. */
export function StepList({ steps, lookup, label }: { steps: ManifestStep[]; lookup: Lookup; label: string }) {
  return (
    <ol aria-label={label} className="space-y-3">
      {steps.map((s, i) => {
        const v = stepView(s, lookup);
        return (
          <li key={i} className="flex gap-3">
            <span aria-hidden className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-surface text-[11px] font-semibold text-muted ring-1 ring-border">
              {i + 1}
            </span>
            <div className="min-w-0 flex-1 space-y-1.5 text-sm">
              <p>
                {v.text}
                {v.unresolved && <span className="ml-1 text-xs text-muted">({UNRESOLVED_NOTE})</span>}
              </p>
              {v.url && (
                <p>
                  <ExternalLink href={v.url} className="btn">
                    {linkLabel(v.url)}
                  </ExternalLink>
                </p>
              )}
              {v.copy && <CopyValue label={stepCopyLabel(s.text)} value={v.copy} />}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

const stepCopyLabel = (text: string) => {
  const m = text.match(/(client id|oauth scopes|scopes|email|id)/i);
  return m ? m[1].replace(/^\w/, (c) => c.toUpperCase()) : "value";
};

/** The collapsible "Where do I get this?" panel of a field. */
export function HowToGet({ field, lookup }: { field: ManifestField; lookup: Lookup }) {
  const h = field.how_to_get;
  if (!h?.steps?.length) return null;
  return (
    <details className="group mt-2 rounded-md border border-border bg-surface/60">
      <summary className="cursor-pointer select-none px-3 py-2 text-sm font-medium text-accent marker:text-muted">
        Where do I get this?
      </summary>
      <div className="space-y-3 border-t border-border px-3 py-3">
        {h.summary && <p className="text-sm text-muted">{h.summary}</p>}
        <StepList steps={h.steps} lookup={lookup} label={`How to get the ${field.label.toLowerCase()}`} />
        {h.docs_url && (
          <p className="text-xs text-muted">
            More detail: <ExternalLink href={h.docs_url}>Google&apos;s documentation</ExternalLink>
          </p>
        )}
      </div>
    </details>
  );
}

const TONE: Record<DiagnosticStatus, string> = {
  ok: "text-ok",
  fail: "text-bad",
  pending: "text-warn",
  skipped: "text-muted",
};

export function StatusIcon({ status }: { status: DiagnosticStatus }) {
  const common = { width: 16, height: 16, viewBox: "0 0 16 16", fill: "none", stroke: "currentColor", strokeWidth: 1.8, "aria-hidden": true } as const;
  if (status === "ok")
    return (
      <svg {...common} className={TONE.ok}>
        <circle cx="8" cy="8" r="6.5" />
        <path d="M5 8.2l2 2 4-4.2" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    );
  if (status === "fail")
    return (
      <svg {...common} className={TONE.fail}>
        <circle cx="8" cy="8" r="6.5" />
        <path d="M5.8 5.8l4.4 4.4M10.2 5.8l-4.4 4.4" strokeLinecap="round" />
      </svg>
    );
  if (status === "pending")
    return (
      <svg {...common} className={TONE.pending}>
        <circle cx="8" cy="8" r="6.5" />
        <path d="M8 4.5V8l2.3 1.5" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    );
  return (
    <svg {...common} className={TONE.skipped}>
      <circle cx="8" cy="8" r="6.5" strokeDasharray="2 2" />
      <path d="M5.5 8h5" strokeLinecap="round" />
    </svg>
  );
}

const ROW: Record<DiagnosticStatus, string> = {
  ok: "border-border",
  fail: "border-bad/40 bg-bad/5",
  pending: "border-warn/40 bg-warn/5",
  skipped: "border-border opacity-70",
};

/** The checklist from a diagnose call. The summary line is a live status region. */
export function DiagnosticsList({
  diagnostics,
  stale,
  existing,
  children,
}: {
  diagnostics: Diagnostic[];
  stale?: boolean;
  /** Checks of a saved connector rather than a draft. */
  existing?: boolean;
  children?: ReactNode;
}) {
  const state = checklistState(diagnostics);
  return (
    <div className="space-y-2" data-testid="diagnostics" data-state={state}>
      <p
        role="status"
        className={`text-sm font-medium ${state === "ok" ? "text-ok" : state === "pending" ? "text-warn" : state === "fail" ? "text-bad" : ""}`}
      >
        {stale ? "Settings changed since this test. Test again." : checklistSummary(diagnostics, existing)}
      </p>
      <ul aria-label="Connection checks" className={`space-y-1.5 ${stale ? "opacity-60" : ""}`}>
        {diagnostics.map((d) => (
          <li key={d.id} className={`flex gap-2.5 rounded-md border px-3 py-2 ${ROW[d.status]}`} data-status={d.status}>
            <span className="mt-0.5 shrink-0">
              <StatusIcon status={d.status} />
            </span>
            <div className="min-w-0 flex-1 space-y-1">
              <p className="flex flex-wrap items-baseline gap-x-2 text-sm">
                <span className="font-medium">{d.label}</span>
                <span className={`text-xs font-medium ${TONE[d.status]}`}>{STATUS_TEXT[d.status]}</span>
              </p>
              {d.message && <p className="text-xs text-muted">{d.message}</p>}
              {d.fix && safeUrl(d.fix.url) && (
                <p>
                  <ExternalLink href={d.fix.url} className="btn mt-1 text-xs">
                    {d.fix.label}
                  </ExternalLink>
                </p>
              )}
            </div>
          </li>
        ))}
      </ul>
      {children}
    </div>
  );
}
