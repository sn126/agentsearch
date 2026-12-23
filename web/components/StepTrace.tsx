"use client";

import type { RunEvent } from "@/lib/types";

function summary(e: RunEvent): string {
  const d = e.data as Record<string, unknown>;
  switch (e.type) {
    case "tool_call": {
      const input = (d.input ?? d.args ?? {}) as Record<string, unknown>;
      const what = input.objective ?? (Array.isArray(input.doc_ids) ? `${input.doc_ids.length} docs` : "");
      return `${d.name ?? "tool"}(${what ? JSON.stringify(what) : ""})`;
    }
    case "tool_result":
      return `${d.name ?? "tool"} → ${d.n_results ?? (Array.isArray(d.results) ? d.results.length : "?")} results`;
    case "progress":
      return `step ${d.step ?? "?"} · considered ${d.sources_considered ?? 0} · read ${d.sources_read ?? 0}`;
    case "source":
      return `${d.sid} ${d.title ?? d.doc_id}`;
    case "state":
      return String(d.state ?? d.status);
    case "final":
      return String(d.status ?? "done");
    case "error":
      return String(d.message ?? d.code ?? "error");
    default:
      return JSON.stringify(d).slice(0, 120);
  }
}

export function StepTrace({ events, progress }: { events: RunEvent[]; progress?: { sources_considered?: number; sources_read?: number } }) {
  const steps = events.filter((e) => e.type !== "delta");
  if (!steps.length) return null;
  return (
    <details className="group mt-2 text-xs">
      <summary className="cursor-pointer select-none text-muted hover:text-fg">
        Trace · {steps.filter((e) => e.type === "tool_call").length} tool calls
        {progress?.sources_considered !== undefined &&
          ` · ${progress.sources_considered} sources considered, ${progress.sources_read ?? 0} read`}
      </summary>
      <ol className="mt-2 space-y-0.5 border-l border-border pl-3 font-mono">
        {steps.map((e) => (
          <li key={e.seq} className="flex gap-2">
            <span className="w-6 shrink-0 text-right text-muted">{e.seq}</span>
            <span className={`w-20 shrink-0 ${e.type === "error" ? "text-bad" : "text-muted"}`}>{e.type}</span>
            <span className="min-w-0 truncate" title={JSON.stringify(e.data)}>
              {summary(e)}
            </span>
          </li>
        ))}
      </ol>
    </details>
  );
}
