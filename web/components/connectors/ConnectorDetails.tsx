"use client";

import { SafeExternalLink } from "@/lib/safeMarkdown";
import { useQuery } from "@tanstack/react-query";
import { SyncError } from "@/components/connectors/SyncError";
import { StatusDot } from "@/components/ui";
import { api } from "@/lib/api";
import { relativeTime, skipReasonHint, skipReasonText } from "@/lib/connectors";
import type { ConnectorDetails as Details } from "@/lib/types";

function Breakdown({ reasons }: { reasons: Record<string, number> }) {
  const entries = Object.entries(reasons).sort((a, b) => b[1] - a[1]);
  if (!entries.length) return null;
  return (
    <ul className="flex flex-wrap gap-2" aria-label="Not indexed, by reason">
      {entries.map(([code, n]) => (
        <li key={code} className="chip" title={skipReasonHint(code) ?? undefined}>
          {n.toLocaleString("en-US")} · {skipReasonText(code)}
        </li>
      ))}
    </ul>
  );
}

function Body({ d, kind }: { d: Details; kind?: string }) {
  const shown = d.skipped_files.length;
  return (
    <div className="space-y-4">
      <section aria-label="Sync history" className="space-y-1">
        <p className="label">Sync history</p>
        {d.runs.length === 0 ? (
          <p className="text-xs text-muted">No syncs yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="text-muted">
                <tr>
                  <th className="py-1 pr-3 font-normal">When</th>
                  <th className="py-1 pr-3 font-normal">Status</th>
                  <th className="py-1 pr-3 font-normal">Added or updated</th>
                  <th className="py-1 pr-3 font-normal">Deleted</th>
                  <th className="py-1 pr-3 font-normal">Not indexed</th>
                  <th className="py-1 font-normal">Error</th>
                </tr>
              </thead>
              <tbody>
                {d.runs.map((r) => (
                  <tr key={r.id} className="border-t border-border align-top">
                    <td className="py-1 pr-3 whitespace-nowrap">
                      <time dateTime={r.started_at}>{relativeTime(r.started_at)}</time>
                    </td>
                    <td className="py-1 pr-3"><StatusDot state={r.status} /></td>
                    <td className="py-1 pr-3 tabular-nums">{r.docs_upserted}</td>
                    <td className="py-1 pr-3 tabular-nums">{r.docs_deleted}</td>
                    <td className="py-1 pr-3 tabular-nums">{r.docs_skipped}</td>
                    <td className="py-1">
                      {r.error ? (
                        <SyncError raw={r.error} kind={kind} count={r.errors} />
                      ) : r.errors ? (
                        <span className="text-bad">{`${r.errors} error${r.errors === 1 ? "" : "s"}`}</span>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <section aria-label="Files not indexed" className="space-y-2">
        <p className="label">Not indexed</p>
        {d.skipped_total === 0 ? (
          <p className="text-xs text-muted">Every file found was indexed.</p>
        ) : (
          <>
            <Breakdown reasons={d.skip_reasons} />
            <ul className="divide-y divide-border text-sm">
              {d.skipped_files.map((f) => (
                <li key={f.source_id} className="py-1.5">
                  <div className="flex flex-wrap items-baseline gap-x-2">
                    {f.uri ? (
                      <SafeExternalLink href={f.uri}>{f.title}</SafeExternalLink>
                    ) : (
                      <span>{f.title}</span>
                    )}
                    <span className="text-xs text-warn">{skipReasonText(f.reason)}</span>
                  </div>
                  {(f.detail || skipReasonHint(f.reason)) && <p className="text-xs text-muted">{f.detail ?? skipReasonHint(f.reason)}</p>}
                </li>
              ))}
            </ul>
            {d.skipped_total > shown && (
              <p className="text-xs text-muted">
                Showing the first {shown.toLocaleString("en-US")} of {d.skipped_total.toLocaleString("en-US")}.
              </p>
            )}
          </>
        )}
      </section>
    </div>
  );
}

export function ConnectorDetails({ id, name, kind }: { id: string; name: string; kind?: string }) {
  const q = useQuery({ queryKey: ["connector-details", id], queryFn: () => api.connectorDetails(id) });
  return (
    <div className="rounded-md border border-border bg-surface/50 p-3" role="region" aria-label={`Details of ${name}`}>
      {q.isPending ? (
        <p role="status" className="text-sm text-muted">Loading details…</p>
      ) : q.isError || !q.data ? (
        <p role="alert" className="text-sm text-bad">The details could not be loaded. Try again in a moment.</p>
      ) : (
        <Body d={q.data} kind={kind} />
      )}
    </div>
  );
}
