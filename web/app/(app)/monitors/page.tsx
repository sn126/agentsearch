"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { ErrorNote, PageTitle, RequireKey } from "@/components/ui";
import { api } from "@/lib/api";
import { documentHref } from "@/lib/citations";
import { NOTIFICATIONS_KEY, useMonitorNotifications } from "@/lib/monitors";
import type { Monitor } from "@/lib/types";

const schema = z.object({
  query: z.string().trim().min(1, "Enter what to watch for"),
  webhook_url: z.union([z.literal(""), z.url("Must be a URL")]),
});
type Form = z.infer<typeof schema>;

export default function MonitorsPage() {
  return (
    <RequireKey feature="monitors">
      <Monitors />
    </RequireKey>
  );
}

function Monitors() {
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["monitors"], queryFn: api.listMonitors });
  const [open, setOpen] = useState<string | null>(null);
  const form = useForm<Form>({ resolver: zodResolver(schema), defaultValues: { query: "", webhook_url: "" } });
  const create = useMutation({
    mutationFn: (v: Form) => api.createMonitor(v.query, v.webhook_url || null),
    onSuccess: () => {
      form.reset();
      qc.invalidateQueries({ queryKey: ["monitors"] });
    },
  });
  const del = useMutation({
    mutationFn: (id: string) => api.deleteMonitor(id),
    onSuccess: (_d, id) => {
      if (open === id) setOpen(null);
      qc.invalidateQueries({ queryKey: ["monitors"] });
    },
  });
  const errs = form.formState.errors;

  return (
    <>
      <PageTitle sub="Get notified here when a newly indexed document you can read matches what you watch for.">Monitors</PageTitle>
      <form onSubmit={form.handleSubmit((v) => create.mutate(v))} className="card mb-5 p-4" noValidate>
        <label htmlFor="mq" className="label">
          Watch for
        </label>
        <div className="flex gap-3">
          <input id="mq" className="input flex-1" placeholder="e.g. new contracts with Acme" aria-invalid={!!errs.query} {...form.register("query")} />
          <button type="submit" className="btn btn-primary" disabled={create.isPending}>
            {create.isPending ? "Creating…" : "Create monitor"}
          </button>
        </div>
        {errs.query && <p role="alert" className="mt-1 text-xs text-bad">{errs.query.message}</p>}
        <details className="mt-3 text-sm" open={!!errs.webhook_url || undefined}>
          <summary className="cursor-pointer text-muted">Also send matches to a webhook (optional)</summary>
          <div className="mt-2">
            <label htmlFor="mw" className="label">
              Webhook URL
            </label>
            <input id="mw" className="input font-mono text-xs" placeholder="https://…" aria-invalid={!!errs.webhook_url} {...form.register("webhook_url")} />
            {errs.webhook_url && <p role="alert" className="mt-1 text-xs text-bad">{errs.webhook_url.message}</p>}
            <p className="mt-1 text-xs text-muted">Matches always show on this page; a webhook also receives each one as a JSON POST.</p>
          </div>
        </details>
      </form>
      <Notifications />
      <h2 className="mb-2 mt-6 text-sm font-semibold">Your monitors</h2>
      <ErrorNote error={create.error ?? del.error ?? list.error} />
      {list.isPending && <p className="text-sm text-muted">Loading…</p>}
      {list.data && list.data.length === 0 && <p className="text-sm text-muted">No monitors yet.</p>}
      <ul className="space-y-2">
        {list.data?.map((m) => (
          <MonitorRow
            key={m.id}
            m={m}
            open={open === m.id}
            onToggle={() => setOpen(open === m.id ? null : m.id)}
            onDelete={() => {
              if (window.confirm(`Delete monitor "${m.query}"?`)) del.mutate(m.id);
            }}
            deleting={del.isPending && del.variables === m.id}
          />
        ))}
      </ul>
    </>
  );
}

/** In-app notifications: newest matches first; opening the page marks them seen (the nav badge clears). */
function Notifications() {
  const qc = useQueryClient();
  const q = useMonitorNotifications();
  const unread = q.data?.unread ?? 0;
  const seen = useMutation({
    mutationFn: api.markMonitorsSeen,
    // keep this page's "new" marks until the next visit; only the nav badge clears now
    onSuccess: () => qc.setQueriesData<{ unread: number }>({ queryKey: [NOTIFICATIONS_KEY] }, (d) => (d ? { ...d, unread: 0 } : d)),
  });
  const { mutate } = seen;
  useEffect(() => {
    if (unread > 0) mutate();
  }, [unread, mutate]);
  const items = q.data?.notifications ?? [];
  return (
    <section aria-label="Notifications" className="card p-4">
      <h2 className="mb-2 text-sm font-semibold">
        Notifications {items.some((n) => n.unread) && <span className="ml-1 text-xs font-normal text-accent">{items.filter((n) => n.unread).length} new</span>}
      </h2>
      <ErrorNote error={q.error} />
      {q.isPending && <p className="text-xs text-muted">Loading…</p>}
      {q.data && items.length === 0 && <p className="text-sm text-muted">No matches yet. New documents that match a monitor show up here.</p>}
      {items.length > 0 && (
        <ul className="divide-y divide-border">
          {items.map((n) => (
            <li key={n.id} className="flex items-baseline gap-3 py-2 text-sm">
              <span aria-hidden className={`h-2 w-2 shrink-0 rounded-full ${n.unread ? "bg-accent" : "bg-transparent"}`} />
              <div className="min-w-0 flex-1">
                <Link href={documentHref(n.doc_id)} className={`truncate hover:underline ${n.unread ? "font-medium" : ""}`}>
                  {n.title || n.doc_id}
                </Link>
                {n.unread && <span className="sr-only"> (new)</span>}
                <div className="text-xs text-muted">matched “{n.query}”</div>
              </div>
              <time className="shrink-0 text-xs text-muted" dateTime={n.created_at}>
                {new Date(n.created_at).toLocaleString()}
              </time>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function MonitorRow(p: { m: Monitor; open: boolean; onToggle: () => void; onDelete: () => void; deleting: boolean }) {
  const { m } = p;
  const panel = `events-${m.id}`;
  return (
    <li className="card">
      <div className="flex items-center gap-3 p-3">
        <button type="button" onClick={p.onToggle} aria-expanded={p.open} aria-controls={panel} className="min-w-0 flex-1 text-left">
          <span className="font-medium">{m.query}</span>
          <span className="ml-2 text-xs text-muted">
            {m.active ? "active" : "paused"} · created {new Date(m.created_at).toLocaleDateString()}
            {m.webhook_url && <> · <span className="font-mono">{m.webhook_url}</span></>}
          </span>
        </button>
        <button type="button" className="btn" onClick={p.onToggle} aria-expanded={p.open} aria-controls={panel}>
          {p.open ? "Hide matches" : "Matches"}
        </button>
        <button type="button" className="btn btn-danger" onClick={p.onDelete} disabled={p.deleting} aria-label={`Delete monitor ${m.query}`}>
          Delete
        </button>
      </div>
      {p.open && <Events id={panel} monitorId={m.id} webhook={!!m.webhook_url} />}
    </li>
  );
}

function Events({ id, monitorId, webhook }: { id: string; monitorId: string; webhook: boolean }) {
  const q = useQuery({ queryKey: ["monitor-events", monitorId], queryFn: () => api.monitorEvents(monitorId), refetchInterval: 15_000 });
  return (
    <div id={id} className="border-t border-border p-3">
      <ErrorNote error={q.error} />
      {q.isPending && <p className="text-xs text-muted">Loading…</p>}
      {q.data && q.data.length === 0 && <p className="text-xs text-muted">No matches yet.</p>}
      {q.data && q.data.length > 0 && (
        <table className="w-full text-xs">
          <caption className="sr-only">Monitor events</caption>
          <thead className="text-left text-muted">
            <tr>
              <th scope="col" className="py-1 font-medium">Document</th>
              <th scope="col" className="py-1 font-medium">Version</th>
              <th scope="col" className="py-1 font-medium">Matched</th>
              {webhook && <th scope="col" className="py-1 font-medium">Webhook</th>}
            </tr>
          </thead>
          <tbody className="font-mono">
            {q.data.map((e) => (
              <tr key={e.id} className="border-t border-border">
                <td className="py-1 pr-3">{e.doc_id}</td>
                <td className="py-1 pr-3">v{e.doc_version}</td>
                <td className="py-1 pr-3">{new Date(e.created_at).toLocaleString()}</td>
                {webhook && (
                  <td className={`py-1 ${e.delivered_at ? "text-ok" : "text-warn"}`} title={e.last_error ?? undefined}>
                    {e.delivered_at ? "delivered" : `pending · ${e.attempts} attempts`}
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
