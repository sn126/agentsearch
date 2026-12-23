"use client";

import type { ProgressStep } from "@/lib/progress";

/** The research loop's steps as a quiet checklist; the current one pulses. Announced politely as steps are added. */
export function ProgressSteps({ steps, live = true }: { steps: ProgressStep[]; live?: boolean }) {
  if (!steps.length) return null;
  return (
    <ol className="space-y-1 text-sm" aria-label="Research progress" aria-live={live ? "polite" : undefined}>
      {steps.map((s) => (
        <li key={s.key} className="flex items-start gap-2">
          <span aria-hidden className="mt-[3px] flex h-3.5 w-3.5 shrink-0 items-center justify-center">
            {s.state === "done" ? (
              <svg viewBox="0 0 16 16" className="h-3.5 w-3.5 text-ok" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <path d="M3.5 8.5l3 3 6-7" />
              </svg>
            ) : (
              <span className="h-2 w-2 animate-pulse rounded-full bg-accent" />
            )}
          </span>
          <span className={`min-w-0 ${s.state === "done" ? "text-muted" : "text-fg"}`}>
            <span className="break-words">{s.label}</span>
            {s.detail && <span className="text-muted"> · {s.detail}</span>}
            <span className="sr-only">{s.state === "done" ? " (done)" : " (in progress)"}</span>
          </span>
        </li>
      ))}
    </ol>
  );
}
