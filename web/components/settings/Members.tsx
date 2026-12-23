"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useForm, useWatch } from "react-hook-form";
import { z } from "zod";
import { SecretOnce } from "@/components/SecretOnce";
import { ErrorNote, Section } from "@/components/ui";
import { ROLE_INFO, ROLE_LABEL } from "@/lib/admin";
import { api } from "@/lib/api";
import { parseGroups, secretReveal, type SecretOnce as SecretState } from "@/lib/signup";
import { ROLES, type Member, type Role } from "@/lib/types";

const addSchema = z.object({
  email: z.string().trim().email("Enter a valid email address"),
  groups: z.string(),
  role: z.enum(["member", "admin", "security_admin", "auditor"]),
});
type AddForm = z.infer<typeof addSchema>;

/** Workspace members (admin): add, set role and groups, remove. Shared by Settings and the admin console. */
export function Members({ meId }: { meId?: string }) {
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["members"], queryFn: api.listMembers });
  const [shown, setShown] = useState<(SecretState & { email: string }) | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const refresh = () => qc.invalidateQueries({ queryKey: ["members"] });
  const form = useForm<AddForm>({ resolver: zodResolver(addSchema), defaultValues: { email: "", groups: "", role: "member" } });
  const add = useMutation({
    mutationFn: (v: AddForm) => api.addMember({ email: v.email, groups: parseGroups(v.groups), role: v.role }),
    onSuccess: (r, v) => {
      setShown({ ...secretReveal(r.api_key), email: v.email });
      form.reset();
      refresh();
    },
  });
  const patch = useMutation({
    mutationFn: (a: { id: string; groups?: string[]; role?: Role }) => api.patchMember(a.id, { groups: a.groups, role: a.role }),
    onSuccess: () => {
      setEditing(null);
      refresh();
    },
  });
  const del = useMutation({
    mutationFn: (id: string) => api.deleteMember(id),
    onSuccess: () => {
      setConfirm(null);
      refresh();
    },
  });
  const errs = form.formState.errors;
  const role = useWatch({ control: form.control, name: "role" }) ?? "member";
  return (
    <Section title="Members" sub="Add teammates, set their groups and role. Removing a member revokes their keys at once.">
      <form onSubmit={form.handleSubmit((v) => add.mutate(v))} className="card mb-3 grid gap-3 p-4 md:grid-cols-[1.2fr_1fr_10rem_auto]" noValidate>
        <div>
          <label htmlFor="m-email" className="label">Email</label>
          <input id="m-email" type="email" className="input" placeholder="teammate@company.com" aria-invalid={!!errs.email} {...form.register("email")} />
          {errs.email && <p role="alert" className="mt-1 text-xs text-bad">{errs.email.message}</p>}
        </div>
        <div>
          <label htmlFor="m-groups" className="label">Groups <span className="font-normal">(comma separated)</span></label>
          <input id="m-groups" className="input font-mono text-xs" placeholder="eng, finance" {...form.register("groups")} />
        </div>
        <div>
          <label htmlFor="m-role" className="label">Role</label>
          <select id="m-role" className="input" aria-describedby="m-role-help" {...form.register("role")}>
            <RoleOptions />
          </select>
        </div>
        <div className="flex items-end">
          <button type="submit" className="btn btn-primary" disabled={add.isPending}>
            {add.isPending ? "Adding…" : "Add member"}
          </button>
        </div>
        <p id="m-role-help" className="text-xs text-muted md:col-span-4">
          <span className="font-medium text-fg">{ROLE_LABEL[role]}</span>: {ROLE_INFO[role]}
        </p>
      </form>
      {shown?.secret && (
        <div className="mb-3">
          <SecretOnce title={`API key for ${shown.email}`} secret={shown.secret} doneLabel="I have saved it" onDone={() => setShown(null)}>
            <p className="text-xs text-muted">Hand this key to {shown.email}; they paste it on the sign-in page.</p>
          </SecretOnce>
        </div>
      )}
      <ErrorNote error={add.error ?? patch.error ?? del.error ?? list.error} />
      {list.isPending && <p className="text-sm text-muted">Loading…</p>}
      {list.data && (
        <div className="card overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="sr-only">Workspace members</caption>
            <thead className="text-left text-xs text-muted">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium">Member</th>
                <th scope="col" className="px-3 py-2 font-medium">Role</th>
                <th scope="col" className="px-3 py-2 font-medium">Groups</th>
                <th scope="col" className="px-3 py-2 font-medium">Keys</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody>
              {list.data.map((m) => (
                <MemberRow
                  key={m.id}
                  m={m}
                  isMe={m.id === meId}
                  editing={editing === m.id}
                  confirming={confirm === m.id}
                  busy={patch.isPending || del.isPending}
                  onEdit={() => setEditing(m.id)}
                  onCancelEdit={() => setEditing(null)}
                  onSaveGroups={(groups) => patch.mutate({ id: m.id, groups })}
                  onRole={(role) => patch.mutate({ id: m.id, role })}
                  onAsk={() => setConfirm(m.id)}
                  onCancel={() => setConfirm(null)}
                  onRemove={() => del.mutate(m.id)}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Section>
  );
}

function MemberRow(p: {
  m: Member;
  isMe: boolean;
  editing: boolean;
  confirming: boolean;
  busy: boolean;
  onEdit: () => void;
  onCancelEdit: () => void;
  onSaveGroups: (g: string[]) => void;
  onRole: (r: Role) => void;
  onAsk: () => void;
  onCancel: () => void;
  onRemove: () => void;
}) {
  const { m } = p;
  const [text, setText] = useState(m.groups.join(", "));
  return (
    <tr className="border-t border-border align-top">
      <td className="px-3 py-2">
        {m.email}
        {p.isMe && <span className="chip ml-2">you</span>}
        {m.display_name && <div className="text-xs text-muted">{m.display_name}</div>}
      </td>
      <td className="px-3 py-2">
        <select
          className="input w-auto py-1 text-xs"
          aria-label={`Role of ${m.email}`}
          value={m.role}
          title={ROLE_INFO[m.role] ?? undefined}
          disabled={p.busy}
          onChange={(e) => p.onRole(e.target.value as Role)}
        >
          <RoleOptions />
        </select>
      </td>
      <td className="px-3 py-2">
        {p.editing ? (
          <form
            className="flex items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              p.onSaveGroups(parseGroups(text));
            }}
          >
            <input className="input font-mono text-xs" aria-label={`Groups of ${m.email}`} value={text} onChange={(e) => setText(e.target.value)} />
            <button type="submit" className="btn btn-primary" disabled={p.busy}>Save</button>
            <button type="button" className="btn" onClick={p.onCancelEdit}>Cancel</button>
          </form>
        ) : m.groups.length === 0 ? (
          <span className="text-xs text-muted">none</span>
        ) : (
          <span className="flex flex-wrap gap-1">
            {m.groups.map((g) => (
              <span key={g} className="chip">{g}</span>
            ))}
          </span>
        )}
      </td>
      <td className="px-3 py-2 text-xs text-muted">{m.keys}</td>
      <td className="px-3 py-2 text-right">
        {p.confirming ? (
          <span className="inline-flex flex-wrap items-center justify-end gap-2" role="group" aria-label={`Confirm removing ${m.email}`}>
            <span className="text-xs text-bad">Remove {m.email}? Their keys stop working.</span>
            <button type="button" className="btn btn-danger" onClick={p.onRemove} disabled={p.busy}>
              {p.busy ? "Removing…" : "Yes, remove"}
            </button>
            <button type="button" className="btn" onClick={p.onCancel}>Cancel</button>
          </span>
        ) : (
          <span className="inline-flex gap-2">
            {!p.editing && (
              <button type="button" className="btn" onClick={p.onEdit} aria-label={`Edit groups of ${m.email}`}>
                Edit groups
              </button>
            )}
            <button type="button" className="btn btn-danger" onClick={p.onAsk} aria-label={`Remove ${m.email}`}>
              Remove
            </button>
          </span>
        )}
      </td>
    </tr>
  );
}

export function RoleOptions() {
  return (
    <>
      {ROLES.map((r) => (
        <option key={r} value={r}>
          {ROLE_LABEL[r]}
        </option>
      ))}
    </>
  );
}
