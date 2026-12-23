"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState } from "react";
import { ErrorNote } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { PRODUCT } from "@/lib/brand";
import { makeLookup, placeholders, valueLabel } from "@/lib/connect";
import type { HandoffPublic } from "@/lib/types";
import { CopyValue, StepList } from "./connect-ui";

const day = (iso: string) => new Date(iso).toLocaleDateString(undefined, { month: "long", day: "numeric", year: "numeric" });

/** The page body for a loaded handoff. Pure: the data and callbacks come in, so it renders in tests. */
export function HandoffCard({
  h,
  onComplete,
  completing,
  error,
}: {
  h: HandoffPublic;
  onComplete?: (note: string) => void;
  completing?: boolean;
  error?: unknown;
}) {
  const id = useId();
  const [note, setNote] = useState("");
  const who = h.requester_email ?? "Someone on your team";
  const lookup = makeLookup(h.values);
  // Values the steps already show with copy buttons are not repeated below.
  const used = new Set(h.steps.flatMap((s) => [...placeholders(s.copy), ...placeholders(s.url), ...placeholders(s.text)]));
  const extra = Object.entries(h.values).filter(([k]) => !used.has(k));

  return (
    <article className="space-y-5" aria-labelledby={`${id}-title`}>
      <header className="space-y-1">
        <p className="text-xs font-medium uppercase tracking-wide text-muted">Request from {h.tenant_display}</p>
        <h1 id={`${id}-title`} className="text-xl font-semibold tracking-tight">
          {who} needs your help to connect {h.kind_title}
        </h1>
        <p className="text-sm text-muted">
          They are setting up search over their {h.kind_title} documents ({h.method_label.toLowerCase()}). One step needs an admin. It takes about two
          minutes and changes nothing else in your account.
        </p>
      </header>

      {h.note && (
        <blockquote className="rounded-md border-l-4 border-accent/50 bg-surface px-4 py-2 text-sm">
          <p className="whitespace-pre-wrap">{h.note}</p>
          <footer className="mt-1 text-xs text-muted">— {who}</footer>
        </blockquote>
      )}

      {h.status === "expired" ? (
        <div role="status" className="rounded-md border border-border bg-surface px-4 py-3 text-sm">
          <p className="font-medium">This link has expired.</p>
          <p className="text-muted">Links work for 14 days. Ask {who} to send a new one; nothing was changed.</p>
        </div>
      ) : (
        <>
          <section aria-labelledby={`${id}-steps`} className="card space-y-4 p-5">
            <h2 id={`${id}-steps`} className="font-semibold">
              What to do
            </h2>
            <StepList steps={h.steps} lookup={lookup} label="Steps" />
            {extra.length > 0 && (
              <div className="space-y-2 border-t border-border pt-3">
                {extra.map(([k, v]) => (
                  <div key={k}>
                    <p className="label">{valueLabel(k)}</p>
                    <CopyValue label={valueLabel(k)} value={v} />
                  </div>
                ))}
              </div>
            )}
          </section>

          {h.status === "done" ? (
            <div role="status" tabIndex={-1} className="rounded-md border border-ok/40 bg-ok/5 px-4 py-3 text-sm outline-none">
              <p className="font-medium text-ok">Marked done. Thank you!</p>
              <p className="text-muted">{who} can see this and will test the connection. You can close this page.</p>
            </div>
          ) : (
            <section aria-labelledby={`${id}-done`} className="card space-y-3 p-5">
              <h2 id={`${id}-done`} className="font-semibold">
                Finished?
              </h2>
              <p className="text-sm text-muted">Let {who} know, so they can test the connection.</p>
              <div>
                <label htmlFor={`${id}-note`} className="label">
                  Note back (optional)
                </label>
                <textarea
                  id={`${id}-note`}
                  rows={2}
                  className="input"
                  placeholder="Done. Google says it can take a few minutes to apply."
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                />
              </div>
              <button type="button" className="btn btn-primary" onClick={() => onComplete?.(note)} disabled={completing}>
                {completing ? "Sending…" : "I've done this"}
              </button>
              <ErrorNote error={error} />
            </section>
          )}
        </>
      )}
      <p className="text-xs text-muted">
        Requested {day(h.created_at)}. This page never asks you to sign in to {PRODUCT}, and the link holds no passwords or keys.
      </p>
    </article>
  );
}

export function HandoffView({ token }: { token: string }) {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["handoff", token], queryFn: () => api.getHandoff(token), retry: false, enabled: !!token });
  const statusRef = useRef<HTMLDivElement>(null);
  const done = useMutation({
    mutationFn: (note: string) => api.completeHandoff(token, note.trim() || undefined),
    onSuccess: (h) => {
      if (h && typeof h === "object" && "status" in h) qc.setQueryData(["handoff", token], h);
      else void qc.invalidateQueries({ queryKey: ["handoff", token] });
    },
  });
  useEffect(() => {
    if (done.isSuccess) statusRef.current?.querySelector<HTMLElement>("[role=status]")?.focus();
  }, [done.isSuccess]);

  return (
    <div ref={statusRef} className="mx-auto max-w-2xl">
      {q.isPending ? (
        <p role="status" className="text-sm text-muted">
          Loading the request…
        </p>
      ) : q.error ? (
        q.error instanceof ApiError && (q.error.status === 404 || q.error.status === 410) ? (
          <div role="alert" className="card space-y-1 p-5 text-sm">
            <p className="font-medium">{q.error.status === 410 ? "This link has expired." : "This link is not valid."}</p>
            <p className="text-muted">Check that you copied the whole link, or ask the person who sent it for a new one.</p>
          </div>
        ) : (
          <ErrorNote error={q.error} />
        )
      ) : (
        <HandoffCard h={q.data} onComplete={(n) => done.mutate(n)} completing={done.isPending} error={done.error} />
      )}
    </div>
  );
}
