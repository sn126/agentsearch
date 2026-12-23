"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useMe } from "@/components/ScopeGate";
import { CopyButton, SecretOnce } from "@/components/SecretOnce";
import { Members } from "@/components/settings/Members";
import { ErrorNote, PageTitle, Section } from "@/components/ui";
import { can, fmtTime, ROLE_INFO, ROLE_LABEL, roleOf } from "@/lib/admin";
import type { ScimToken } from "@/lib/admin-types";
import { api, API_URL } from "@/lib/api";
import { relativeTime } from "@/lib/connectors";
import { ROLES, type ApiKeyRow } from "@/lib/types";
import { Badge, ConfirmInline, DataTable, Empty, Loading, Note, Th } from "./bits";

export function MembersScreen() {
  const me = useMe();
  const role = roleOf(me.data);
  const users = can(role, "users.manage");
  const scim = can(role, "scim.manage");
  return (
    <>
      <PageTitle sub="Who is in the workspace, what each role may do, and the tokens your identity provider uses to keep members in sync.">Members &amp; roles</PageTitle>
      <div className="space-y-10">
        <RoleGuide />
        {!users && (
          <Note>
            <span className="text-muted">Only workspace admins can add members, change roles or issue keys for others. Your role can manage SCIM tokens below.</span>
          </Note>
        )}
        {users && <Members meId={me.data?.user_id} />}
        {scim && <ScimTokens />}
        {users && <MemberKeys />}
      </div>
    </>
  );
}

export function RoleGuide() {
  return (
    <section aria-label="Roles">
      <h2 className="mb-3 font-semibold tracking-tight">Roles</h2>
      <dl className="grid gap-3 sm:grid-cols-2">
        {ROLES.map((r) => (
          <div key={r} className="card px-3 py-2.5">
            <dt className="text-sm font-medium">{ROLE_LABEL[r]}</dt>
            <dd className="text-xs text-muted">{ROLE_INFO[r]}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

// ---------- SCIM tokens ----------

const SCIM_SOURCES = [
  { id: "entra", label: "Microsoft Entra ID" },
  { id: "okta", label: "Okta" },
  { id: "generic", label: "Other SCIM 2.0 client" },
] as const;

export const scimBaseUrl = (path?: string | null) => `${API_URL}${path || "/scim/v2"}`;

export function ScimTokens() {
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["admin", "scim-tokens"], queryFn: api.scimTokens });
  const [source, setSource] = useState<string>("entra");
  const [label, setLabel] = useState("");
  const [shown, setShown] = useState<{ token: string; base: string } | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const refresh = () => qc.invalidateQueries({ queryKey: ["admin", "scim-tokens"] });
  const create = useMutation({
    mutationFn: () => api.createScimToken({ source, label: label.trim() || undefined }),
    onSuccess: (r) => {
      setShown({ token: r.token, base: scimBaseUrl(r.scim_base_path) });
      setLabel("");
      refresh();
    },
  });
  const revoke = useMutation({
    mutationFn: (id: string) => api.revokeScimToken(id),
    onSuccess: () => {
      setConfirm(null);
      refresh();
    },
  });
  return (
    <Section title="SCIM provisioning" sub="Your identity provider creates, updates and removes members and groups through SCIM. Give it the base URL and a token.">
      <form
        className="card mb-3 grid gap-3 p-4 md:grid-cols-[14rem_1fr_auto]"
        aria-label="Create a SCIM token"
        onSubmit={(e) => {
          e.preventDefault();
          create.mutate();
        }}
      >
        <div>
          <label htmlFor="scim-source" className="label">Identity provider</label>
          <select id="scim-source" className="input" value={source} onChange={(e) => setSource(e.target.value)}>
            {SCIM_SOURCES.map((s) => (
              <option key={s.id} value={s.id}>{s.label}</option>
            ))}
          </select>
        </div>
        <div>
          <label htmlFor="scim-label" className="label">
            Label <span className="font-normal">(optional)</span>
          </label>
          <input id="scim-label" className="input" placeholder="production tenant" value={label} onChange={(e) => setLabel(e.target.value)} />
        </div>
        <div className="flex items-end">
          <button type="submit" className="btn btn-primary" disabled={create.isPending}>
            {create.isPending ? "Creating…" : "Create token"}
          </button>
        </div>
      </form>
      {shown && (
        <div className="mb-3">
          <SecretOnce title="Your new SCIM token" secret={shown.token} onDone={() => setShown(null)}>
            <div className="space-y-1 text-xs">
              <p className="text-muted">Paste both into the provisioning settings of your identity provider:</p>
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-muted">SCIM base URL</span>
                <code className="rounded border border-border bg-surface px-1.5 py-0.5 font-mono">{shown.base}</code>
                <CopyButton value={shown.base} label="Copy URL" ariaLabel="Copy the SCIM base URL" />
              </div>
            </div>
          </SecretOnce>
        </div>
      )}
      <ErrorNote error={create.error ?? revoke.error ?? list.error} />
      {list.isPending && <Loading />}
      {list.data && list.data.length === 0 && <Empty>No SCIM tokens yet. Create one above when you set up provisioning in your identity provider.</Empty>}
      {list.data && list.data.length > 0 && (
        <DataTable
          caption="SCIM tokens"
          head={
            <>
              <Th>Token</Th>
              <Th>Provider</Th>
              <Th>Created</Th>
              <Th>Last used</Th>
              <Th right>Actions</Th>
            </>
          }
        >
          {list.data.map((t) => (
            <ScimRow
              key={t.id}
              t={t}
              confirming={confirm === t.id}
              busy={revoke.isPending && revoke.variables === t.id}
              onAsk={() => setConfirm(t.id)}
              onCancel={() => setConfirm(null)}
              onRevoke={() => revoke.mutate(t.id)}
            />
          ))}
        </DataTable>
      )}
    </Section>
  );
}

function ScimRow(p: { t: ScimToken; confirming: boolean; busy: boolean; onAsk: () => void; onCancel: () => void; onRevoke: () => void }) {
  const { t } = p;
  const name = t.label || t.prefix;
  return (
    <tr className="border-t border-border">
      <td className="px-3 py-2">
        {t.label ?? <span className="text-muted">no label</span>}
        <div className="font-mono text-xs text-muted">{t.prefix}…</div>
      </td>
      <td className="px-3 py-2">{SCIM_SOURCES.find((s) => s.id === t.source)?.label ?? t.source}</td>
      <td className="px-3 py-2 text-xs text-muted" title={fmtTime(t.created_at)}>{relativeTime(t.created_at)}</td>
      <td className="px-3 py-2 text-xs text-muted" title={fmtTime(t.last_used_at)}>{relativeTime(t.last_used_at)}</td>
      <td className="px-3 py-2 text-right">
        {t.revoked_at ? (
          <Badge>revoked</Badge>
        ) : p.confirming ? (
          <ConfirmInline
            text="Revoke? Provisioning from this provider stops."
            yes="Yes, revoke"
            busy={p.busy}
            busyLabel="Revoking…"
            onYes={p.onRevoke}
            onCancel={p.onCancel}
            label={`Confirm revoking SCIM token ${name}`}
          />
        ) : (
          <button type="button" className="btn btn-danger" onClick={p.onAsk} aria-label={`Revoke SCIM token ${name}`}>
            Revoke
          </button>
        )}
      </td>
    </tr>
  );
}

// ---------- API keys of a member ----------

export function MemberKeys() {
  const qc = useQueryClient();
  const members = useQuery({ queryKey: ["members"], queryFn: api.listMembers });
  const [userId, setUserId] = useState("");
  const [label, setLabel] = useState("");
  const [shown, setShown] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const keys = useQuery({ queryKey: ["admin", "member-keys", userId], queryFn: () => api.memberKeys(userId), enabled: !!userId });
  const refresh = () => qc.invalidateQueries({ queryKey: ["admin", "member-keys", userId] });
  const create = useMutation({
    mutationFn: () => api.createMemberKey(userId, label.trim() || undefined),
    onSuccess: (r) => {
      setShown(r.api_key);
      setLabel("");
      refresh();
    },
  });
  const revoke = useMutation({
    mutationFn: (id: string) => api.revokeMemberKey(userId, id),
    onSuccess: () => {
      setConfirm(null);
      refresh();
    },
  });
  const who = members.data?.find((m) => m.id === userId);
  return (
    <Section title="API keys of a member" sub="Issue a key for someone who cannot use single sign-on, or revoke a key that leaked. Members manage their own keys in Settings.">
      <div className="card mb-3 grid gap-3 p-4 md:grid-cols-[16rem_1fr_auto]">
        <div>
          <label htmlFor="mk-user" className="label">Member</label>
          <select
            id="mk-user"
            className="input"
            value={userId}
            onChange={(e) => {
              setUserId(e.target.value);
              setShown(null);
              setConfirm(null);
            }}
          >
            <option value="">Choose a member…</option>
            {members.data?.map((m) => (
              <option key={m.id} value={m.id}>{m.email}</option>
            ))}
          </select>
        </div>
        <form
          className="contents"
          onSubmit={(e) => {
            e.preventDefault();
            if (userId) create.mutate();
          }}
        >
          <div>
            <label htmlFor="mk-label" className="label">
              Label <span className="font-normal">(optional)</span>
            </label>
            <input id="mk-label" className="input" placeholder="laptop, CI, …" value={label} onChange={(e) => setLabel(e.target.value)} disabled={!userId} />
          </div>
          <div className="flex items-end">
            <button type="submit" className="btn btn-primary" disabled={!userId || create.isPending}>
              {create.isPending ? "Creating…" : "Create key"}
            </button>
          </div>
        </form>
      </div>
      {shown && who && (
        <div className="mb-3">
          <SecretOnce title={`New API key for ${who.email}`} secret={shown} onDone={() => setShown(null)}>
            <p className="text-xs text-muted">Hand this key to {who.email} over a channel you trust; they paste it on the sign-in page.</p>
          </SecretOnce>
        </div>
      )}
      <ErrorNote error={members.error ?? keys.error ?? create.error ?? revoke.error} />
      {!userId && <Empty>Choose a member to see their keys.</Empty>}
      {userId && keys.isPending && <Loading />}
      {userId && keys.data && keys.data.length === 0 && <Empty>{who?.email ?? "This member"} has no API keys.</Empty>}
      {userId && keys.data && keys.data.length > 0 && (
        <DataTable
          caption={`API keys of ${who?.email ?? "the member"}`}
          head={
            <>
              <Th>Label</Th>
              <Th>Key</Th>
              <Th>Created</Th>
              <Th>Last used</Th>
              <Th right>Actions</Th>
            </>
          }
        >
          {keys.data.map((k) => (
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
        </DataTable>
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
      <td className="px-3 py-2 text-xs text-muted" title={fmtTime(k.created_at)}>{relativeTime(k.created_at)}</td>
      <td className="px-3 py-2 text-xs text-muted" title={fmtTime(k.last_used_at)}>{relativeTime(k.last_used_at)}</td>
      <td className="px-3 py-2 text-right">
        {k.revoked_at ? (
          <Badge>revoked</Badge>
        ) : p.confirming ? (
          <ConfirmInline text="Revoke this key? Anything using it stops working." yes="Yes, revoke" busy={p.busy} busyLabel="Revoking…" onYes={p.onRevoke} onCancel={p.onCancel} label={`Confirm revoking ${name}`} />
        ) : (
          <button type="button" className="btn btn-danger" onClick={p.onAsk} aria-label={`Revoke key ${name}`}>
            Revoke
          </button>
        )}
      </td>
    </tr>
  );
}
