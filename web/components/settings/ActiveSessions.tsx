"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { ErrorNote, Section } from "@/components/ui";
import { api } from "@/lib/api";
import { setSignedOut } from "@/lib/auth";
import type { AuthSession } from "@/lib/types";

const when = (s: string | null) => (s ? new Date(s).toLocaleString() : "never");

/** Account tab: the caller's SSO sign-in sessions (contract item 8). */
export function ActiveSessions() {
  const qc = useQueryClient();
  const router = useRouter();
  const list = useQuery({ queryKey: ["auth-sessions"], queryFn: api.listSessions });
  const [confirm, setConfirm] = useState<string | null>(null);
  const revoke = useMutation({
    mutationFn: (s: AuthSession) => api.revokeSession(s.id),
    onSuccess: (_r, s) => {
      setConfirm(null);
      if (s.current) {
        // Revoking this browser's own session is a sign-out.
        setSignedOut();
        qc.clear();
        router.replace("/signin");
        return;
      }
      qc.invalidateQueries({ queryKey: ["auth-sessions"] });
    },
  });
  return (
    <Section title="Active sessions" sub="Browsers signed in to your account (single sign-on, Google or an API key). Sessions expire on their own; revoke one to sign that browser out now.">
      <ErrorNote error={revoke.error ?? list.error} />
      {list.isPending && <p className="text-sm text-muted">Loading…</p>}
      {list.data && list.data.length === 0 && <p className="text-sm text-muted">No active sessions.</p>}
      {list.data && list.data.length > 0 && (
        <div className="card overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="sr-only">Active sessions</caption>
            <thead className="text-left text-xs text-muted">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium">Session</th>
                <th scope="col" className="px-3 py-2 font-medium">Created</th>
                <th scope="col" className="px-3 py-2 font-medium">Last used</th>
                <th scope="col" className="px-3 py-2 font-medium">Expires</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody>
              {list.data.map((s) => (
                <tr key={s.id} className="border-t border-border" data-session={s.id}>
                  <td className="px-3 py-2">
                    <span className="font-mono text-xs">{s.prefix}…</span>
                    {s.current && <span className="chip ml-2">this session</span>}
                  </td>
                  <td className="px-3 py-2 text-xs text-muted">{when(s.created_at)}</td>
                  <td className="px-3 py-2 text-xs text-muted">{when(s.last_used_at)}</td>
                  <td className="px-3 py-2 text-xs text-muted">{when(s.expires_at)}</td>
                  <td className="px-3 py-2 text-right">
                    {confirm === s.id ? (
                      <span className="inline-flex flex-wrap items-center justify-end gap-2" role="group" aria-label={`Confirm revoking session ${s.prefix}`}>
                        <span className="text-xs text-bad">
                          {s.current ? "Revoke this session? You will be signed out." : "Revoke this session? That browser is signed out."}
                        </span>
                        <button type="button" className="btn btn-danger" onClick={() => revoke.mutate(s)} disabled={revoke.isPending}>
                          {revoke.isPending ? "Revoking…" : "Yes, revoke"}
                        </button>
                        <button type="button" className="btn" onClick={() => setConfirm(null)}>
                          Cancel
                        </button>
                      </span>
                    ) : (
                      <button type="button" className="btn btn-danger" onClick={() => setConfirm(s.id)} aria-label={`Revoke session ${s.prefix}`}>
                        Revoke
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Section>
  );
}
