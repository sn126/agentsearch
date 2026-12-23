"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { SecretOnce } from "@/components/SecretOnce";
import { ErrorNote, Section } from "@/components/ui";
import { api } from "@/lib/api";
import { normaliseScopes } from "@/lib/scopes";
import { parseGroups, secretDismiss, secretReveal, type SecretOnce as SecretState } from "@/lib/signup";
import { SCOPES, type ServiceAccount } from "@/lib/types";

const usd = (n: number) => `$${Number(n).toFixed(2)}`;
const when = (s: string | null) => (s ? new Date(s).toLocaleString() : "never");

const schema = z.object({
  name: z
    .string()
    .trim()
    .min(1, "Enter a name")
    .regex(/^[a-z0-9][a-z0-9-]*$/, "Lowercase letters, digits and dashes only"),
  groups: z.string(),
  scopes: z.array(z.string()).min(1, "Pick at least one scope"),
  budget: z
    .string()
    .trim()
    .refine((v) => v === "" || (Number.isFinite(Number(v)) && Number(v) > 0), "Enter an amount above 0, or leave empty"),
});
type Form = z.infer<typeof schema>;

/** "" -> null (no limit). */
export const parseBudget = (v: string): number | null => (v.trim() === "" ? null : Number(v));

function ScopeBoxes({ idPrefix, register }: { idPrefix: string; register: ReturnType<typeof useForm<Form>>["register"] }) {
  return (
    <fieldset className="flex flex-wrap gap-x-4 gap-y-1">
      <legend className="label">Scopes</legend>
      {SCOPES.map((s) => (
        <label key={s} htmlFor={`${idPrefix}-${s}`} className="flex items-center gap-1.5 text-sm">
          <input id={`${idPrefix}-${s}`} type="checkbox" value={s} {...register("scopes")} />
          <span className="font-mono text-xs">{s}</span>
        </label>
      ))}
    </fieldset>
  );
}

interface Rotation {
  sa: ServiceAccount;
  secret: string | null;
  oldKeys: { id: string; label: string }[];
  /** "ask" until the admin decides what to do with the old keys. */
  old: "ask" | "revoked" | "kept";
}

export function ServiceAccounts() {
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["service-accounts"], queryFn: api.listServiceAccounts });
  const [shown, setShown] = useState<(SecretState & { name: string }) | null>(null);
  const [rotation, setRotation] = useState<Rotation | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const refresh = () => qc.invalidateQueries({ queryKey: ["service-accounts"] });
  const form = useForm<Form>({ resolver: zodResolver(schema), defaultValues: { name: "", groups: "", scopes: ["search"], budget: "" } });
  const create = useMutation({
    mutationFn: (v: Form) =>
      api.createServiceAccount({ name: v.name, groups: parseGroups(v.groups), scopes: normaliseScopes(v.scopes), monthly_budget_usd: parseBudget(v.budget) }),
    onSuccess: (r, v) => {
      setShown({ ...secretReveal(r.api_key), name: v.name });
      form.reset();
      refresh();
    },
  });
  const patch = useMutation({
    mutationFn: (a: { id: string; groups: string[]; scopes: string[]; budget: number | null }) =>
      api.patchServiceAccount(a.id, { groups: a.groups, scopes: a.scopes, monthly_budget_usd: a.budget }),
    onSuccess: () => {
      setEditing(null);
      refresh();
    },
  });
  const del = useMutation({
    mutationFn: (id: string) => api.deleteServiceAccount(id),
    onSuccess: () => {
      setConfirm(null);
      refresh();
    },
  });
  const rotate = useMutation({
    mutationFn: async (sa: ServiceAccount): Promise<Rotation> => {
      const before = (await api.listServiceAccountKeys(sa.id)).filter((k) => !k.revoked_at);
      const k = await api.createServiceAccountKey(sa.id);
      return { sa, secret: k.api_key, oldKeys: before.map((b) => ({ id: b.id, label: b.label ?? b.prefix ?? "key" })), old: before.length ? "ask" : "kept" };
    },
    onSuccess: (r) => {
      setRotation(r);
      refresh();
    },
  });
  const revokeOld = useMutation({
    mutationFn: async (r: Rotation) => {
      for (const k of r.oldKeys) await api.revokeServiceAccountKey(r.sa.id, k.id);
    },
    onSuccess: () => {
      setRotation((r) => (r ? { ...r, old: "revoked" } : r));
      refresh();
    },
  });
  const errs = form.formState.errors;
  return (
    <Section title="Service accounts" sub="Non-human identities for integrations. Each has its own groups, scopes and monthly budget, and can never be an admin.">
      <form onSubmit={form.handleSubmit((v) => create.mutate(v))} className="card mb-3 space-y-3 p-4" noValidate aria-label="Create service account">
        <div className="grid gap-3 md:grid-cols-[1fr_1fr_10rem_auto]">
          <div>
            <label htmlFor="sa-name" className="label">Name</label>
            <input id="sa-name" className="input font-mono text-xs" placeholder="ci-indexer" aria-invalid={!!errs.name} {...form.register("name")} />
            {errs.name && <p role="alert" className="mt-1 text-xs text-bad">{errs.name.message}</p>}
          </div>
          <div>
            <label htmlFor="sa-groups" className="label">Groups <span className="font-normal">(comma separated)</span></label>
            <input id="sa-groups" className="input font-mono text-xs" placeholder="eng, finance" {...form.register("groups")} />
          </div>
          <div>
            <label htmlFor="sa-budget" className="label">Monthly budget <span className="font-normal">(USD, optional)</span></label>
            <input id="sa-budget" inputMode="decimal" className="input" placeholder="no limit" aria-invalid={!!errs.budget} {...form.register("budget")} />
            {errs.budget && <p role="alert" className="mt-1 text-xs text-bad">{errs.budget.message}</p>}
          </div>
          <div className="flex items-end">
            <button type="submit" className="btn btn-primary" disabled={create.isPending}>
              {create.isPending ? "Creating…" : "Create account"}
            </button>
          </div>
        </div>
        <ScopeBoxes idPrefix="sa-new" register={form.register} />
        {errs.scopes && <p role="alert" className="text-xs text-bad">{errs.scopes.message}</p>}
      </form>

      {shown?.secret && (
        <div className="mb-3">
          <SecretOnce title={`API key for ${shown.name}`} secret={shown.secret} onDone={() => setShown(null)}>
            <p className="text-xs text-muted">Put this key in the integration&apos;s secret store; it is the account&apos;s only credential.</p>
          </SecretOnce>
        </div>
      )}
      {rotation && (
        <div className="mb-3 space-y-3">
          {rotation.secret && (
            <SecretOnce title={`New key for ${rotation.sa.name}`} secret={rotation.secret} onDone={() => setRotation((r) => (r ? { ...r, secret: secretDismiss().secret } : r))}>
              <p className="text-xs text-muted">Deploy it, then revoke the old key below.</p>
            </SecretOnce>
          )}
          {rotation.old === "ask" && (
            <div role="group" aria-label="Old keys" className="flex flex-wrap items-center gap-2 rounded-md border border-border bg-surface p-3 text-sm">
              <span>
                {rotation.oldKeys.length} older key{rotation.oldKeys.length === 1 ? "" : "s"} of {rotation.sa.name} still work
                {rotation.oldKeys.length > 0 && <span className="text-muted"> ({rotation.oldKeys.map((k) => k.label).join(", ")})</span>}.
              </span>
              <button type="button" className="btn btn-danger" disabled={revokeOld.isPending} onClick={() => revokeOld.mutate(rotation)}>
                {revokeOld.isPending ? "Revoking…" : "Revoke old keys"}
              </button>
              <button type="button" className="btn" onClick={() => setRotation((r) => (r ? { ...r, old: "kept" } : r))}>
                Keep them for now
              </button>
            </div>
          )}
          {rotation.old === "revoked" && <p role="status" className="text-sm text-muted">Old keys of {rotation.sa.name} are revoked.</p>}
          {!rotation.secret && rotation.old !== "ask" && (
            <button type="button" className="btn" onClick={() => setRotation(null)}>
              Dismiss
            </button>
          )}
        </div>
      )}
      <ErrorNote error={create.error ?? patch.error ?? del.error ?? rotate.error ?? revokeOld.error ?? list.error} />
      {list.isPending && <p className="text-sm text-muted">Loading…</p>}
      {list.data && list.data.length === 0 && <p className="card p-4 text-sm text-muted">No service accounts yet.</p>}
      {list.data && list.data.length > 0 && (
        <div className="card overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="sr-only">Service accounts</caption>
            <thead className="text-left text-xs text-muted">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium">Account</th>
                <th scope="col" className="px-3 py-2 font-medium">Groups</th>
                <th scope="col" className="px-3 py-2 font-medium">Scopes</th>
                <th scope="col" className="px-3 py-2 font-medium">Last used</th>
                <th scope="col" className="px-3 py-2 font-medium">Spend this month</th>
                <th scope="col" className="px-3 py-2 font-medium">Keys</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody>
              {list.data.map((sa) => (
                <ServiceRow
                  key={sa.id}
                  sa={sa}
                  editing={editing === sa.id}
                  confirming={confirm === sa.id}
                  busy={patch.isPending || del.isPending || rotate.isPending}
                  onEdit={() => setEditing(sa.id)}
                  onCancelEdit={() => setEditing(null)}
                  onSave={(v) => patch.mutate({ id: sa.id, ...v })}
                  onRotate={() => rotate.mutate(sa)}
                  onAsk={() => setConfirm(sa.id)}
                  onCancel={() => setConfirm(null)}
                  onDelete={() => del.mutate(sa.id)}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Section>
  );
}

export function SpendCell({ spent, budget }: { spent: number; budget: number | null }) {
  const ratio = budget && budget > 0 ? Math.min(1, spent / budget) : 0;
  const tone = ratio >= 0.9 ? "bg-bad" : ratio >= 0.7 ? "bg-warn" : "bg-accent";
  return (
    <div className="min-w-32">
      <div>
        {usd(spent)}
        <span className="text-muted">{budget === null ? " (no limit)" : ` of ${usd(budget)}`}</span>
      </div>
      {budget !== null && (
        <div role="progressbar" aria-label="Budget used this month" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(ratio * 100)} className="mt-1 h-1.5 overflow-hidden rounded-full bg-surface">
          <div className={`h-full ${tone}`} style={{ width: `${ratio * 100}%` }} />
        </div>
      )}
    </div>
  );
}

/** In-page confirmation, no browser dialogs. */
export function DeleteConfirm(p: { name: string; busy: boolean; onDelete: () => void; onCancel: () => void }) {
  return (
    <span className="inline-flex flex-wrap items-center justify-end gap-2" role="group" aria-label={`Confirm deleting ${p.name}`}>
      <span className="text-xs text-bad">Delete {p.name}? Its keys stop working at once.</span>
      <button type="button" className="btn btn-danger" onClick={p.onDelete} disabled={p.busy}>
        {p.busy ? "Deleting…" : "Yes, delete"}
      </button>
      <button type="button" className="btn" onClick={p.onCancel}>Cancel</button>
    </span>
  );
}

export function ServiceRow(p: {
  sa: ServiceAccount;
  editing: boolean;
  confirming: boolean;
  busy: boolean;
  onEdit: () => void;
  onCancelEdit: () => void;
  onSave: (v: { groups: string[]; scopes: string[]; budget: number | null }) => void;
  onRotate: () => void;
  onAsk: () => void;
  onCancel: () => void;
  onDelete: () => void;
}) {
  const { sa } = p;
  return (
    <>
      <tr className="border-t border-border align-top">
        <td className="px-3 py-2">
          {sa.name}
          <div className="font-mono text-xs text-muted">{sa.email}</div>
        </td>
        <td className="px-3 py-2">
          {sa.groups.length === 0 ? <span className="text-xs text-muted">none</span> : <span className="flex flex-wrap gap-1">{sa.groups.map((g) => <span key={g} className="chip">{g}</span>)}</span>}
        </td>
        <td className="px-3 py-2">
          <span className="flex flex-wrap gap-1">{sa.scopes.map((s) => <span key={s} className="chip font-mono">{s}</span>)}</span>
        </td>
        <td className="px-3 py-2 text-xs text-muted">{when(sa.last_used_at)}</td>
        <td className="px-3 py-2"><SpendCell spent={sa.spent_usd} budget={sa.monthly_budget_usd} /></td>
        <td className="px-3 py-2 text-xs text-muted">{sa.keys}</td>
        <td className="px-3 py-2 text-right">
          {p.confirming ? (
            <DeleteConfirm name={sa.name} busy={p.busy} onDelete={p.onDelete} onCancel={p.onCancel} />
          ) : (
            <span className="inline-flex gap-2">
              {!p.editing && <button type="button" className="btn" onClick={p.onEdit} aria-label={`Edit ${sa.name}`}>Edit</button>}
              <button type="button" className="btn" onClick={p.onRotate} disabled={p.busy} aria-label={`Rotate key of ${sa.name}`}>Rotate key</button>
              <button type="button" className="btn btn-danger" onClick={p.onAsk} aria-label={`Delete ${sa.name}`}>Delete</button>
            </span>
          )}
        </td>
      </tr>
      {p.editing && (
        <tr className="border-t border-border bg-surface/50">
          <td colSpan={7} className="px-3 py-3">
            <EditForm sa={sa} busy={p.busy} onSave={p.onSave} onCancel={p.onCancelEdit} />
          </td>
        </tr>
      )}
    </>
  );
}

function EditForm({ sa, busy, onSave, onCancel }: { sa: ServiceAccount; busy: boolean; onSave: (v: { groups: string[]; scopes: string[]; budget: number | null }) => void; onCancel: () => void }) {
  const form = useForm<Form>({
    resolver: zodResolver(schema.omit({ name: true }).extend({ name: z.string() })),
    defaultValues: { name: sa.name, groups: sa.groups.join(", "), scopes: sa.scopes, budget: sa.monthly_budget_usd === null ? "" : String(sa.monthly_budget_usd) },
  });
  const errs = form.formState.errors;
  return (
    <form
      className="space-y-3"
      aria-label={`Edit ${sa.name}`}
      noValidate
      onSubmit={form.handleSubmit((v) => onSave({ groups: parseGroups(v.groups), scopes: normaliseScopes(v.scopes), budget: parseBudget(v.budget) }))}
    >
      <div className="grid gap-3 md:grid-cols-2">
        <div>
          <label htmlFor={`eg-${sa.id}`} className="label">Groups</label>
          <input id={`eg-${sa.id}`} className="input font-mono text-xs" {...form.register("groups")} />
        </div>
        <div>
          <label htmlFor={`eb-${sa.id}`} className="label">Monthly budget (USD, empty = no limit)</label>
          <input id={`eb-${sa.id}`} inputMode="decimal" className="input" aria-invalid={!!errs.budget} {...form.register("budget")} />
          {errs.budget && <p role="alert" className="mt-1 text-xs text-bad">{errs.budget.message}</p>}
        </div>
      </div>
      <ScopeBoxes idPrefix={`es-${sa.id}`} register={form.register} />
      {errs.scopes && <p role="alert" className="text-xs text-bad">{errs.scopes.message}</p>}
      <p className="text-xs text-muted">Scope changes apply to new keys; rotate the key to pick them up.</p>
      <div className="flex gap-2">
        <button type="submit" className="btn btn-primary" disabled={busy}>Save</button>
        <button type="button" className="btn" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}
