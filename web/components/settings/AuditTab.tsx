"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { CopyButton } from "@/components/SecretOnce";
import { ErrorNote, Section } from "@/components/ui";
import { api } from "@/lib/api";
import { dayBound, pagerCursor, pagerNext, pagerPrev, pagerStart, type Pager } from "@/lib/audit";
import { AUDIT_ACTIONS, type AuditFilters, type AuditRow } from "@/lib/types";

interface FormState {
  user_id: string;
  user_label: string;
  doc_id: string;
  doc_label: string;
  action: string;
  from: string;
  to: string;
}
const blank: FormState = { user_id: "", user_label: "", doc_id: "", doc_label: "", action: "", from: "", to: "" };

export const toFilters = (f: FormState): AuditFilters => ({
  user_id: f.user_id || undefined,
  doc_id: f.doc_id || undefined,
  action: f.action || undefined,
  since: dayBound(f.from, false),
  until: dayBound(f.to, true),
});

const when = (s: string) => new Date(s).toLocaleString();

export function AuditTab() {
  const [form, setForm] = useState<FormState>(blank);
  const [pager, setPager] = useState<Pager>(pagerStart);
  const filters = toFilters(form);
  const members = useQuery({ queryKey: ["members"], queryFn: api.listMembers });
  const page = useQuery({
    queryKey: ["audit", filters, pagerCursor(pager)],
    queryFn: () => api.audit(filters, pagerCursor(pager)),
  });
  const set = (patch: Partial<FormState>) => {
    setForm((f) => ({ ...f, ...patch }));
    setPager(pagerStart);
  };
  const rows = page.data?.rows ?? [];
  const known = members.data?.some((m) => m.id === form.user_id);
  const active = JSON.stringify(form) !== JSON.stringify(blank);

  return (
    <Section title="Audit" sub="Who searched, read or was denied which documents. Click a user or a document to filter to it.">
      <form className="card mb-3 grid gap-3 p-4 md:grid-cols-5" onSubmit={(e) => e.preventDefault()} aria-label="Audit filters">
        <div>
          <label htmlFor="a-user" className="label">User</label>
          <select id="a-user" className="input" value={form.user_id} onChange={(e) => set({ user_id: e.target.value, user_label: e.target.selectedOptions[0]?.text ?? "" })}>
            <option value="">All users</option>
            {form.user_id && !known && <option value={form.user_id}>{form.user_label || form.user_id}</option>}
            {members.data?.map((m) => (
              <option key={m.id} value={m.id}>{m.email}</option>
            ))}
          </select>
        </div>
        <div>
          <label htmlFor="a-doc" className="label">Document id</label>
          <input id="a-doc" className="input font-mono text-xs" placeholder="any" value={form.doc_id} onChange={(e) => set({ doc_id: e.target.value.trim(), doc_label: "" })} />
          {form.doc_id && form.doc_label && <p className="mt-1 truncate text-xs text-muted">{form.doc_label}</p>}
        </div>
        <div>
          <label htmlFor="a-action" className="label">Action</label>
          <select id="a-action" className="input" value={form.action} onChange={(e) => set({ action: e.target.value })}>
            <option value="">All actions</option>
            {AUDIT_ACTIONS.map((a) => (
              <option key={a} value={a}>{a}</option>
            ))}
          </select>
        </div>
        <div>
          <label htmlFor="a-from" className="label">From</label>
          <input id="a-from" type="date" className="input" value={form.from} max={form.to || undefined} onChange={(e) => set({ from: e.target.value })} />
        </div>
        <div>
          <label htmlFor="a-to" className="label">To</label>
          <input id="a-to" type="date" className="input" value={form.to} min={form.from || undefined} onChange={(e) => set({ to: e.target.value })} />
        </div>
      </form>

      <div className="mb-3 flex flex-wrap items-center gap-2">
        {active && (
          <button type="button" className="btn" onClick={() => set(blank)}>
            Clear filters
          </button>
        )}
        <CsvExport filters={filters} />
        <Link href="/admin/audit" className="ml-auto text-sm text-accent underline">
          Open the full audit log (admin actions, chain check, JSON export)
        </Link>
      </div>

      <ErrorNote error={page.error} />
      {page.isPending && <p className="text-sm text-muted">Loading…</p>}
      {page.data && rows.length === 0 && (
        <p className="card p-4 text-sm text-muted">{active ? "No access-log entries match these filters." : "No access-log entries yet."}</p>
      )}
      {rows.length > 0 && (
        <div className="card overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="sr-only">Access log</caption>
            <thead className="text-left text-xs text-muted">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium">Time</th>
                <th scope="col" className="px-3 py-2 font-medium">User</th>
                <th scope="col" className="px-3 py-2 font-medium">Action</th>
                <th scope="col" className="px-3 py-2 font-medium">Query</th>
                <th scope="col" className="px-3 py-2 font-medium">Documents</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">Denied</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <AuditRowView key={r.id} r={r} onUser={() => set({ user_id: r.user_id ?? "", user_label: r.user_email ?? "" })} onDoc={(id, title) => set({ doc_id: id, doc_label: title })} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {page.data && (pager.index > 0 || page.data.next_cursor) && (
        <nav aria-label="Audit pages" className="mt-3 flex items-center gap-3 text-sm">
          <button type="button" className="btn" disabled={pager.index === 0} onClick={() => setPager(pagerPrev(pager))}>
            Previous
          </button>
          <span className="text-xs text-muted">Page {pager.index + 1}</span>
          <button type="button" className="btn" disabled={!page.data.next_cursor} onClick={() => setPager(pagerNext(pager, page.data!.next_cursor))}>
            Next
          </button>
        </nav>
      )}
    </Section>
  );
}

export function AuditRowView({ r, onUser, onDoc }: { r: AuditRow; onUser: () => void; onDoc: (id: string, title: string) => void }) {
  return (
    <tr className="border-t border-border align-top">
      <td className="whitespace-nowrap px-3 py-2 text-xs text-muted">{when(r.at)}</td>
      <td className="px-3 py-2">
        {r.user_id ? (
          <button type="button" className="text-left text-accent hover:underline" onClick={onUser} title="Filter to this user">
            {r.user_label ?? r.user_email ?? r.user_id}
          </button>
        ) : (
          <span className="text-muted">{r.user_label ?? r.user_email ?? "unknown"}</span>
        )}
        {r.user_label && r.user_email && <div className="text-xs text-muted">{r.user_email}</div>}
        {r.actor_kind === "service" && <span className="chip ml-2">service</span>}
      </td>
      <td className="px-3 py-2"><span className="chip">{r.action}</span></td>
      <td className="max-w-64 px-3 py-2">{r.query ? <span className="line-clamp-2">{r.query}</span> : <span className="text-muted">none</span>}</td>
      <td className="px-3 py-2">
        {r.docs.length === 0 ? (
          <span className="text-muted">none</span>
        ) : (
          <ul className="space-y-0.5">
            {r.docs.map((d) => (
              <li key={d.doc_id}>
                <button type="button" className="text-left text-accent hover:underline" onClick={() => onDoc(d.doc_id, d.title ?? d.doc_id)} title={`Filter to ${d.doc_id}`}>
                  {d.title ?? d.doc_id}
                </button>
              </li>
            ))}
          </ul>
        )}
      </td>
      <td className="px-3 py-2 text-right">{r.denied_count > 0 ? <span className="chip border-bad/40 text-bad">{r.denied_count}</span> : <span className="text-muted">0</span>}</td>
    </tr>
  );
}

/** Fetches the CSV (downloads may be blocked), offers a blob link, and keeps a Copy CSV fallback. */
function CsvExport({ filters }: { filters: AuditFilters }) {
  const key = JSON.stringify(filters);
  const [ready, setReady] = useState<{ csv: string; url: string; key: string } | null>(null);
  const last = useRef<string | null>(null);
  const fetchCsv = useMutation({
    mutationFn: () => api.auditCsv(filters),
    onSuccess: (csv) => {
      if (last.current) URL.revokeObjectURL(last.current);
      last.current = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
      setReady({ csv, url: last.current, key });
    },
  });
  useEffect(() => () => {
    if (last.current) URL.revokeObjectURL(last.current);
  }, []);
  // The prepared CSV belongs to the filters it was fetched with.
  const csv = ready && ready.key === key ? ready : null;
  return (
    <>
      <button type="button" className="btn" onClick={() => fetchCsv.mutate()} disabled={fetchCsv.isPending}>
        {fetchCsv.isPending ? "Preparing CSV…" : "Export CSV"}
      </button>
      {csv && (
        <span className="flex items-center gap-2 text-sm" role="status">
          <a className="btn" href={csv.url} download="audit.csv">
            Download audit.csv
          </a>
          <CopyButton value={csv.csv} label="Copy CSV" />
          <span className="text-xs text-muted">{Math.max(0, csv.csv.trim().split("\n").length - 1)} rows</span>
        </span>
      )}
      <ErrorNote error={fetchCsv.error} />
    </>
  );
}
