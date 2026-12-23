"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { AdminOnly, SecretOnce } from "@/components/SecretOnce";
import { ServiceNotice } from "@/components/ScopeGate";
import { ActiveSessions } from "@/components/settings/ActiveSessions";
import { AuditTab } from "@/components/settings/AuditTab";
import { SsoTab } from "@/components/settings/SsoTab";
import { Members } from "@/components/settings/Members";
import { ServiceAccounts } from "@/components/settings/ServiceAccounts";
import { ErrorNote, PageTitle, RequireKey, Section } from "@/components/ui";
import { api } from "@/lib/api";
import { useSessionKey } from "@/lib/auth";
import { isService } from "@/lib/scopes";
import { secretDismiss, secretReveal, type SecretOnce as SecretState } from "@/lib/signup";
import type { ApiKeyRow } from "@/lib/types";

const usd = (n: number) => `$${Number(n).toFixed(2)}`;
const when = (s: string | null) => (s ? new Date(s).toLocaleString() : "never");

export default function SettingsPage() {
  return (
    <RequireKey>
      <Settings />
    </RequireKey>
  );
}

type Tab = "account" | "service" | "audit" | "sso";

function Settings() {
  const key = useSessionKey();
  const me = useQuery({ queryKey: ["me", key], queryFn: api.me, enabled: !!key });
  const [tab, setTab] = useState<Tab>("account");
  const admin = me.data?.role === "admin" && !isService(me.data);
  if (me.data && isService(me.data))
    return (
      <>
        <PageTitle>Settings</PageTitle>
        <ServiceNotice me={me.data} feature="settings" />
      </>
    );
  const tabs: { id: Tab; label: string }[] = [
    { id: "account", label: "Account" },
    // Admin tabs are not rendered at all for members (or while the role is unknown).
    ...(admin
      ? [
          { id: "service" as const, label: "Service accounts" },
          { id: "audit" as const, label: "Audit" },
          { id: "sso" as const, label: "Single sign-on" },
        ]
      : []),
  ];
  const current = admin ? tab : "account";
  return (
    <>
      <PageTitle sub={me.data ? `${me.data.email} · ${me.data.role ?? "member"}` : undefined}>Settings</PageTitle>
      <ErrorNote error={me.error} />
      {tabs.length > 1 && (
        <div role="tablist" aria-label="Settings sections" className="mb-5 flex gap-1 border-b border-border">
          {tabs.map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              id={`tab-${t.id}`}
              aria-selected={current === t.id}
              aria-controls={`panel-${t.id}`}
              onClick={() => setTab(t.id)}
              className={`-mb-px border-b-2 px-3 py-1.5 text-sm ${current === t.id ? "border-accent font-medium text-fg" : "border-transparent text-muted hover:text-fg"}`}
            >
              {t.label}
            </button>
          ))}
        </div>
      )}
      <div role="tabpanel" id={`panel-${current}`} aria-labelledby={`tab-${current}`} className="space-y-8">
        {current === "account" && (
          <>
            <MyKeys />
            <ActiveSessions />
            <AdminOnly role={me.data?.role}>
              <Members meId={me.data?.user_id} />
              <Workspace />
            </AdminOnly>
          </>
        )}
        {current === "service" && <ServiceAccounts />}
        {current === "audit" && <AuditTab />}
        {current === "sso" && <SsoTab />}
      </div>
    </>
  );
}

// ---------- My keys ----------

function MyKeys() {
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["keys"], queryFn: api.listKeys });
  const [label, setLabel] = useState("");
  const [shown, setShown] = useState<SecretState>({ secret: null });
  const [confirm, setConfirm] = useState<string | null>(null);
  const create = useMutation({
    mutationFn: () => api.createKey(label.trim() || undefined),
    onSuccess: (r) => {
      setShown(secretReveal(r.api_key));
      setLabel("");
      qc.invalidateQueries({ queryKey: ["keys"] });
    },
  });
  const revoke = useMutation({
    mutationFn: (id: string) => api.revokeKey(id),
    onSuccess: () => {
      setConfirm(null);
      qc.invalidateQueries({ queryKey: ["keys"] });
    },
  });
  return (
    <Section title="My keys" sub="API keys sign you in and authorise API calls. Revoked keys stop working at once.">
      <form
        className="card mb-3 flex flex-wrap items-end gap-3 p-4"
        onSubmit={(e) => {
          e.preventDefault();
          create.mutate();
        }}
      >
        <div className="min-w-48 flex-1">
          <label htmlFor="key-label" className="label">
            Label <span className="font-normal">(optional)</span>
          </label>
          <input id="key-label" className="input" placeholder="laptop, CI, …" value={label} onChange={(e) => setLabel(e.target.value)} />
        </div>
        <button type="submit" className="btn btn-primary" disabled={create.isPending}>
          {create.isPending ? "Creating…" : "Create key"}
        </button>
      </form>
      {shown.secret && (
        <div className="mb-3">
          <SecretOnce title="Your new API key" secret={shown.secret} onDone={() => setShown(secretDismiss())} />
        </div>
      )}
      <ErrorNote error={create.error ?? revoke.error ?? list.error} />
      {list.isPending && <p className="text-sm text-muted">Loading…</p>}
      {list.data && list.data.length === 0 && <p className="text-sm text-muted">No keys.</p>}
      {list.data && list.data.length > 0 && (
        <div className="card overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="sr-only">My API keys</caption>
            <thead className="text-left text-xs text-muted">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium">Label</th>
                <th scope="col" className="px-3 py-2 font-medium">Key</th>
                <th scope="col" className="px-3 py-2 font-medium">Created</th>
                <th scope="col" className="px-3 py-2 font-medium">Last used</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody>
              {list.data.map((k) => (
                <KeyRow
                  key={k.id}
                  k={k}
                  confirming={confirm === k.id}
                  busy={revoke.isPending && revoke.variables === k.id}
                  onAsk={() => setConfirm(k.id)}
                  onCancel={() => setConfirm(null)}
                  onRevoke={() => revoke.mutate(k.id)}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Section>
  );
}

function KeyRow(p: { k: ApiKeyRow; confirming: boolean; busy: boolean; onAsk: () => void; onCancel: () => void; onRevoke: () => void }) {
  const { k } = p;
  const name = k.label || k.prefix || "key";
  return (
    <tr className="border-t border-border">
      <td className="px-3 py-2">{k.label ?? <span className="text-muted">none</span>}</td>
      <td className="px-3 py-2 font-mono text-xs">{k.prefix ? `${k.prefix}…` : "n/a"}</td>
      <td className="px-3 py-2 text-xs text-muted">{when(k.created_at)}</td>
      <td className="px-3 py-2 text-xs text-muted">{when(k.last_used_at)}</td>
      <td className="px-3 py-2 text-right">
        {k.revoked_at ? (
          <span className="chip">revoked</span>
        ) : p.confirming ? (
          <span className="inline-flex items-center gap-2" role="group" aria-label={`Confirm revoking ${name}`}>
            <span className="text-xs text-bad">Revoke this key? Anything using it stops working.</span>
            <button type="button" className="btn btn-danger" onClick={p.onRevoke} disabled={p.busy}>
              {p.busy ? "Revoking…" : "Yes, revoke"}
            </button>
            <button type="button" className="btn" onClick={p.onCancel}>
              Cancel
            </button>
          </span>
        ) : (
          <button type="button" className="btn btn-danger" onClick={p.onAsk} aria-label={`Revoke key ${name}`}>
            Revoke
          </button>
        )}
      </td>
    </tr>
  );
}

// ---------- Workspace (admin) ----------

function Workspace() {
  const q = useQuery({ queryKey: ["tenant"], queryFn: api.tenant });
  const t = q.data;
  const used = t ? t.spent_usd + t.reserved_usd : 0;
  const ratio = t && t.effective_budget_usd > 0 ? Math.min(1, used / t.effective_budget_usd) : 0;
  const tone = ratio >= 0.9 ? "bg-bad" : ratio >= 0.7 ? "bg-warn" : "bg-accent";
  return (
    <Section title="Workspace" sub="Budget and spend for this month.">
      <ErrorNote error={q.error} />
      {q.isPending && <p className="text-sm text-muted">Loading…</p>}
      {t && (
        <div className="card space-y-3 p-4">
          <dl className="grid grid-cols-[9rem_1fr] gap-y-1.5 text-sm">
            <dt className="text-muted">Workspace</dt>
            <dd className="font-mono text-xs">{t.workspace}</dd>
            <dt className="text-muted">Status</dt>
            <dd>{t.status}</dd>
            <dt className="text-muted">Period</dt>
            <dd>{t.period}</dd>
            <dt className="text-muted">Spent</dt>
            <dd>{usd(t.spent_usd)}{t.reserved_usd > 0 && <span className="text-muted"> (+ {usd(t.reserved_usd)} reserved)</span>}</dd>
            <dt className="text-muted">Monthly limit</dt>
            <dd>
              {usd(t.effective_budget_usd)}
              {t.monthly_budget_usd === null && <span className="text-muted"> (deployment default)</span>}
            </dd>
          </dl>
          <div
            role="progressbar"
            aria-label="Budget used this month"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(ratio * 100)}
            className="h-2 overflow-hidden rounded-full bg-surface"
          >
            <div className={`h-full ${tone}`} style={{ width: `${ratio * 100}%` }} />
          </div>
        </div>
      )}
    </Section>
  );
}
