"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState } from "react";
import { ErrorNote } from "@/components/ui";
import { api } from "@/lib/api";
import { adminTitle } from "@/lib/connect";
import type { ManifestMethod } from "@/lib/types";
import { CopyValue, ExternalLink } from "./connect-ui";

/**
 * "Ask your admin": creates a handoff link for the step someone else must do, then follows it until that person
 * presses "I've done this".
 */
export function HandoffPanel({
  kind,
  method,
  values,
  connectorId,
  onTest,
  testing,
}: {
  kind: string;
  method: ManifestMethod;
  values: Record<string, string>;
  connectorId?: string;
  onTest: () => void;
  testing: boolean;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState("");
  const linkRef = useRef<HTMLDivElement>(null);
  const who = adminTitle(kind);
  const create = useMutation({
    mutationFn: () => api.createHandoff({ kind, method: method.id, values, note: note.trim() || undefined, ...(connectorId ? { connector_id: connectorId } : {}) }),
  });
  const created = create.data;
  const list = useQuery({
    queryKey: ["handoffs"],
    queryFn: api.listHandoffs,
    enabled: !!created,
    refetchInterval: (q) => (q.state.data?.find((h) => h.id === created?.id)?.status === "done" ? false : 5000),
  });
  const row = list.data?.find((h) => h.id === created?.id);
  const done = row?.status === "done";

  useEffect(() => {
    if (created) linkRef.current?.focus();
  }, [created]);

  if (!method.handoff) return null;

  if (created)
    return (
      <div className="space-y-3 rounded-md border border-border bg-surface/60 p-3" aria-label="Request sent to your admin" role="region">
        <div ref={linkRef} tabIndex={-1} className="space-y-1 outline-none">
          <p className="text-sm font-medium">Send this link to your {who}</p>
          <p className="text-xs text-muted">
            It shows them exactly what to do, with copy buttons, and needs no sign-in. It works until{" "}
            {new Date(created.expires_at).toLocaleDateString(undefined, { month: "short", day: "numeric" })}.
          </p>
        </div>
        <CopyValue label="Link for your admin" value={created.url} />
        <p className="text-xs">
          <ExternalLink href={created.url}>Preview what they will see</ExternalLink>
        </p>
        <div role="status" className="text-sm">
          {done ? (
            <div className="flex flex-wrap items-center gap-3 rounded-md border border-ok/40 bg-ok/5 px-3 py-2">
              <span>
                <span className="font-medium text-ok">Your admin marked this done.</span>
                {row?.completion_note && <span className="text-muted"> “{row.completion_note}”</span>} Test the connection to confirm.
              </span>
              <button type="button" className="btn btn-primary ml-auto" onClick={onTest} disabled={testing}>
                {testing ? "Testing…" : "Test connection"}
              </button>
            </div>
          ) : (
            <p className="flex items-center gap-2 text-muted">
              <span aria-hidden className="h-2 w-2 animate-pulse rounded-full bg-warn" />
              Waiting for your {who}. This page updates when they are done; you can also close it and come back later.
            </p>
          )}
        </div>
      </div>
    );

  return (
    <div className="space-y-2 rounded-md border border-border bg-surface/60 p-3">
      <p className="text-sm">
        <span className="font-medium">Not a {who}?</span> <span className="text-muted">Send them a link with just these steps. It contains the Client ID and scopes, never the key.</span>
      </p>
      {!open ? (
        <button type="button" className="btn" onClick={() => setOpen(true)}>
          Ask your admin
        </button>
      ) : (
        <div className="space-y-2">
          <label htmlFor={`${id}-note`} className="label">
            Note for your admin (optional)
          </label>
          <textarea
            id={`${id}-note`}
            rows={2}
            className="input"
            placeholder="Hi, could you authorize this for our search tool? Thanks!"
            value={note}
            onChange={(e) => setNote(e.target.value)}
            autoFocus
          />
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn btn-primary" onClick={() => create.mutate()} disabled={create.isPending}>
              {create.isPending ? "Creating link…" : "Create link"}
            </button>
            <button type="button" className="btn" onClick={() => setOpen(false)}>
              Cancel
            </button>
          </div>
          <ErrorNote error={create.error} />
        </div>
      )}
    </div>
  );
}
