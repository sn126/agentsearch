"use client";

import { useInfiniteQuery, useMutation } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { ErrorNote, PageTitle } from "@/components/ui";
import { auditFormFilters, blankAuditForm, detailsText, exportFileName, type AuditForm } from "@/lib/admin";
import type { AuditEntry, AuditVerify } from "@/lib/admin-types";
import { api } from "@/lib/api";
import { AUDIT_ACTIONS, type AuditFilters } from "@/lib/types";
import { Badge, Empty, Loading } from "./bits";
import { useDebounced } from "./Picker";

const when = (s: string) => new Date(s).toLocaleString();

export function AuditScreen() {
  const [form, setForm] = useState<AuditForm>(blankAuditForm);
  const actor = useDebounced(form.actor, 300);
  const filters = auditFormFilters({ ...form, actor });
  const pages = useInfiniteQuery({
    queryKey: ["admin", "audit", filters],
    queryFn: ({ pageParam }) => api.audit(filters, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  const rows = pages.data?.pages.flatMap((p) => p.rows) ?? [];
  const active = JSON.stringify(form) !== JSON.stringify(blankAuditForm);
  const set = (patch: Partial<AuditForm>) => setForm((f) => ({ ...f, ...patch }));

  return (
    <>
      <PageTitle sub="Every search, document read, sign-in and admin change, kept in a hash chain so tampering shows.">Audit log</PageTitle>
      <div className="space-y-4">
        <form className="card grid gap-3 p-4 md:grid-cols-4" onSubmit={(e) => e.preventDefault()} aria-label="Audit filters">
          <div>
            <label htmlFor="au-actor" className="label">Who</label>
            <input id="au-actor" className="input" placeholder="email or name" value={form.actor} onChange={(e) => set({ actor: e.target.value })} />
          </div>
          <div>
            <label htmlFor="au-action" className="label">Action</label>
            <select id="au-action" className="input" value={form.action} onChange={(e) => set({ action: e.target.value })}>
              <option value="">All actions</option>
              {AUDIT_ACTIONS.map((a) => (
                <option key={a} value={a}>{a.replace(/_/g, " ")}</option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="au-since" className="label">From</label>
            <input id="au-since" type="datetime-local" className="input" value={form.since} max={form.until || undefined} onChange={(e) => set({ since: e.target.value })} />
          </div>
          <div>
            <label htmlFor="au-until" className="label">Until</label>
            <input id="au-until" type="datetime-local" className="input" value={form.until} min={form.since || undefined} onChange={(e) => set({ until: e.target.value })} />
          </div>
        </form>

        <div className="flex flex-wrap items-center gap-2">
          {active && (
            <button type="button" className="btn" onClick={() => setForm(blankAuditForm)}>
              Clear filters
            </button>
          )}
          <ExportButton format="csv" filters={filters} />
          <ExportButton format="json" filters={filters} />
          <span className="text-xs text-muted">Exports use the filters above and are recorded in this log.</span>
          <span className="ml-auto" />
          <VerifyChain />
        </div>

        <ErrorNote error={pages.error} />
        {pages.isPending && <Loading />}
        {pages.data && rows.length === 0 && <Empty>{active ? "No entries match these filters. Widen the time range or clear a filter." : "The audit log is empty so far."}</Empty>}
        {rows.length > 0 && <AuditTable rows={rows} />}
        {pages.hasNextPage && (
          <div className="flex items-center gap-3">
            <button type="button" className="btn" onClick={() => pages.fetchNextPage()} disabled={pages.isFetchingNextPage}>
              {pages.isFetchingNextPage ? "Loading…" : "Load more"}
            </button>
            <span className="text-xs text-muted" role="status">{rows.length} entries shown</span>
          </div>
        )}
      </div>
    </>
  );
}

export function AuditTable({ rows }: { rows: AuditEntry[] }) {
  return (
    <div className="card overflow-x-auto">
      <table className="w-full text-sm">
        <caption className="sr-only">Audit log entries, newest first</caption>
        <thead className="text-left text-xs text-muted">
          <tr>
            <th scope="col" className="px-3 py-2 font-medium">Time</th>
            <th scope="col" className="px-3 py-2 font-medium">Who</th>
            <th scope="col" className="px-3 py-2 font-medium">Action</th>
            <th scope="col" className="px-3 py-2 font-medium">Target</th>
            <th scope="col" className="px-3 py-2 font-medium">Details</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <AuditRowView key={r.id} r={r} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

const ACTION_TONE = (a: string) =>
  /denied|failed|revoked|deleted|removed|erasure|deactivated/.test(a) ? "warn" : /changed|created|added|configured|retention|legal_hold|role/.test(a) ? "accent" : "muted";

export function AuditRowView({ r }: { r: AuditEntry }) {
  const details = detailsText(r.details);
  return (
    <tr className="border-t border-border align-top">
      <td className="whitespace-nowrap px-3 py-2 text-xs text-muted">
        {when(r.at)}
        {typeof r.seq === "number" && <div className="font-mono text-[11px]">#{r.seq}</div>}
      </td>
      <td className="px-3 py-2">
        {r.user_label ?? r.user_email ?? <span className="text-muted">system</span>}
        {r.user_label && r.user_email && <div className="text-xs text-muted">{r.user_email}</div>}
        {r.actor_kind === "service" && <span className="chip ml-1">service</span>}
      </td>
      <td className="px-3 py-2">
        <Badge tone={ACTION_TONE(r.action)}>{r.action}</Badge>
        {r.denied_count > 0 && <div className="mt-0.5 text-xs text-bad">{r.denied_count} denied</div>}
      </td>
      <td className="max-w-72 px-3 py-2">
        {r.target_type && (
          <div className="text-xs">
            <span className="text-muted">{r.target_type.replace(/_/g, " ")}</span> <span className="block max-w-56 truncate font-mono" title={r.target_id ?? undefined}>{r.target_id}</span>
          </div>
        )}
        {r.query && <div className="line-clamp-2">“{r.query}”</div>}
        {r.docs.length > 0 && (
          <ul className="space-y-0.5 text-xs">
            {r.docs.slice(0, 3).map((d) => (
              <li key={d.doc_id}>
                <Link href={`/documents/${encodeURIComponent(d.doc_id)}`} className="text-accent hover:underline">{d.title ?? d.doc_id}</Link>
              </li>
            ))}
            {r.docs.length > 3 && <li className="text-muted">and {r.docs.length - 3} more</li>}
          </ul>
        )}
        {!r.target_type && !r.query && r.docs.length === 0 && <span className="text-xs text-muted">none</span>}
      </td>
      <td className="max-w-72 px-3 py-2 text-xs">
        {details ? (
          <span className="line-clamp-2 break-words font-mono text-[11px] text-muted" title={JSON.stringify(r.details)}>
            {details}
          </span>
        ) : (
          <span className="text-muted">none</span>
        )}
        {r.redacted_at && <Badge>redacted</Badge>}
      </td>
    </tr>
  );
}

/** Fetches the export with the current filters and saves it via a Blob URL; a link stays as a fallback. */
function ExportButton({ format, filters }: { format: "csv" | "json"; filters: AuditFilters }) {
  const [ready, setReady] = useState<{ url: string; name: string; key: string } | null>(null);
  const last = useRef<string | null>(null);
  const key = JSON.stringify(filters);
  const run = useMutation({
    mutationFn: () => api.auditExport(format, filters),
    onSuccess: (body) => {
      if (last.current) URL.revokeObjectURL(last.current);
      last.current = URL.createObjectURL(new Blob([body], { type: format === "csv" ? "text/csv" : "application/json" }));
      const name = exportFileName(format);
      setReady({ url: last.current, name, key });
      const a = document.createElement("a");
      a.href = last.current;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
    },
  });
  useEffect(
    () => () => {
      if (last.current) URL.revokeObjectURL(last.current);
    },
    [],
  );
  const shown = ready && ready.key === key ? ready : null;
  return (
    <>
      <button type="button" className="btn" onClick={() => run.mutate()} disabled={run.isPending}>
        {run.isPending ? `Preparing ${format.toUpperCase()}…` : `Export ${format.toUpperCase()}`}
      </button>
      {shown && (
        <a role="status" className="text-xs text-accent underline" href={shown.url} download={shown.name}>
          Save {shown.name} again
        </a>
      )}
      {run.error && <ErrorNote error={run.error} />}
    </>
  );
}

function VerifyChain() {
  const v = useMutation({ mutationFn: api.auditVerify });
  return (
    <div className="flex flex-wrap items-center gap-2" aria-live="polite">
      <button type="button" className="btn" onClick={() => v.mutate()} disabled={v.isPending}>
        {v.isPending ? "Verifying…" : "Verify chain"}
      </button>
      {v.error && <ErrorNote error={v.error} />}
      {v.data && <VerifyResult r={v.data} />}
    </div>
  );
}

export function VerifyResult({ r }: { r: AuditVerify }) {
  if (r.ok)
    return (
      <span role="status" data-testid="verify-ok" className="text-xs text-ok">
        Chain intact: {r.rows} entries checked{typeof r.head_seq === "number" ? ` up to #${r.head_seq}` : ""}
        {r.redacted ? `, ${r.redacted} redacted by retention` : ""}.
      </span>
    );
  return (
    <div role="alert" data-testid="verify-bad" className="w-full rounded-md border border-bad/40 bg-bad/5 px-3 py-2 text-sm text-bad">
      <p className="font-medium">The chain does not verify ({r.rows} entries checked). Entries may have been changed or removed.</p>
      <ul className="mt-1 list-disc pl-5 text-xs">
        {r.problems.map((p) => (
          <li key={p}>{p}</li>
        ))}
      </ul>
    </div>
  );
}
