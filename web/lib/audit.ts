// Audit tab helpers (contract item 7): filter query strings, row normalisation, pagination by cursor stack.

import type { AuditFilters, AuditPage, AuditRow } from "./types";

/** Query string for /v1/tenant/audit(.csv); empty filters are dropped. */
export function auditParams(f: AuditFilters, cursor?: string | null): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(f)) if (v) q.set(k, v);
  if (cursor) q.set("cursor", cursor);
  const s = q.toString();
  return s ? `?${s}` : "";
}

/** `<input type=date>` value (YYYY-MM-DD) to an ISO bound; `until` is the end of that day. */
export function dayBound(date: string, end: boolean): string | undefined {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return undefined;
  return new Date(`${date}T${end ? "23:59:59.999" : "00:00:00.000"}Z`).toISOString();
}

export function normaliseAudit(raw: unknown): AuditPage {
  const o = (raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {}) as Record<string, unknown>;
  const list = (Array.isArray(raw) ? raw : (o.rows ?? o.items ?? o.entries ?? [])) as Record<string, unknown>[];
  const rows = list.map((r): AuditRow => {
    const rawDocs = Array.isArray(r.documents) ? r.documents : r.docs;
    let docs = Array.isArray(rawDocs) ? (rawDocs as { doc_id: string; title?: string | null }[]).map((d) => ({ doc_id: d.doc_id, title: d.title ?? null })) : [];
    if (!docs.length && Array.isArray(r.doc_ids)) {
      const titles = (Array.isArray(r.doc_titles) ? r.doc_titles : Array.isArray(r.titles) ? r.titles : []) as (string | null)[];
      docs = (r.doc_ids as string[]).map((id, i) => ({ doc_id: id, title: titles[i] ?? null }));
    }
    return {
      id: String(r.id),
      at: String(r.at),
      user_id: (r.user_id ?? r.actor_user_id ?? null) as string | null,
      user_email: (r.actor_email ?? r.user_email ?? r.email ?? null) as string | null,
      user_label: (r.actor_label ?? r.user_label ?? null) as string | null,
      actor_kind: r.actor_kind === "service" ? "service" : "human",
      action: String(r.action),
      query: (r.query ?? null) as string | null,
      run_id: (r.run_id ?? null) as string | null,
      docs,
      denied_count: Number(r.denied_count ?? 0),
      key_id: (r.key_id ?? null) as string | null,
      request_id: (r.request_id ?? null) as string | null,
      seq: typeof r.seq === "number" ? r.seq : null,
      target_type: (r.target_type ?? null) as string | null,
      target_id: (r.target_id ?? null) as string | null,
      details: r.details && typeof r.details === "object" && !Array.isArray(r.details) ? (r.details as Record<string, unknown>) : null,
      redacted_at: (r.redacted_at ?? null) as string | null,
      entry_hash: (r.entry_hash ?? null) as string | null,
    };
  });
  return { rows, next_cursor: (o.next_cursor ?? o.cursor ?? null) as string | null };
}

/** Cursor pagination with back/forward: `cursors[i]` is the cursor that fetches page i (page 0 has none). */
export interface Pager {
  cursors: (string | null)[];
  index: number;
}
export const pagerStart: Pager = { cursors: [null], index: 0 };
export const pagerCursor = (p: Pager) => p.cursors[p.index];
export const pagerNext = (p: Pager, next: string | null): Pager =>
  next ? { cursors: [...p.cursors.slice(0, p.index + 1), next], index: p.index + 1 } : p;
export const pagerPrev = (p: Pager): Pager => (p.index > 0 ? { ...p, index: p.index - 1 } : p);
