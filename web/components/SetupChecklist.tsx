"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useMe } from "@/components/ScopeGate";
import Link from "next/link";
import type { ReactNode } from "react";
import { api, ApiError } from "@/lib/api";
import { canDismiss, dismissedLocally, exampleQuestion, onboardingSteps, rememberDismissed, showChecklist, useOnboarding } from "@/lib/onboarding";
import type { Onboarding } from "@/lib/types";

/** First-run guidance: connect a source, wait for the first sync, ask a question, invite teammates. */
export function SetupChecklist({ page }: { page: "chat" | "search" }) {
  const q = useOnboarding();
  const qc = useQueryClient();
  const me = useMe();
  const workspace = me.data ? `${me.data.tenant_id}:${me.data.user_id}` : null;
  const [hiddenNow, setHiddenNow] = useState(false);
  const dismiss = useMutation({
    mutationFn: () => api.dismissOnboarding(),
    // A dropped request (flaky network, HTTP/3 reset) must not lose the server copy: retry a few times.
    retry: (n, e) => n < 3 && !(e instanceof ApiError && e.status >= 400 && e.status < 500),
    // Hide at once and remember it in this browser too, so a reload never brings it back even if the server
    // copy is missing; the server copy makes it hold in other browsers.
    onMutate: () => {
      rememberDismissed(workspace);
      setHiddenNow(true);
      qc.setQueriesData<Onboarding>({ queryKey: ["onboarding"] }, (d) => (d ? { ...d, dismissed: true } : d));
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ["onboarding"] }),
  });
  const o = q.data;
  // Wait for /v1/me: the browser copy of the dismissal is keyed by workspace and user, so rendering before it is
  // known flashed the checklist (with its Dismiss button) on page loads after a dismissal.
  if (!o || (me.isPending && !o.dismissed) || !showChecklist(o, hiddenNow || dismissedLocally(workspace))) return null;
  const admin = o.role === "admin";
  const steps = Object.fromEntries(onboardingSteps(o).map((s) => [s.id, s]));
  const example = exampleQuestion(o.sample_titles);
  const allDone = canDismiss(o);

  return (
    <section aria-label="Set up your workspace" data-testid="setup-checklist" className="card border-accent/40 p-4">
      <div className="flex items-start gap-3">
        <div className="flex-1">
          <h2 className="font-semibold">{allDone ? "You are set up" : "Get started"}</h2>
          <p className="text-sm text-muted">
            {allDone ? "Everything below is done. Dismiss this when you no longer need it." : `Search and chat answer from your connected sources, so ${page === "chat" ? "chat" : "search"} needs a few things first.`}
          </p>
        </div>
        {allDone && (
          <button type="button" className="btn text-xs" onClick={() => dismiss.mutate()} disabled={dismiss.isPending}>
            {dismiss.isPending ? "Dismissing…" : "Dismiss"}
          </button>
        )}
      </div>
      <ol className="mt-3 space-y-2.5 text-sm">
        <Item n={1} done={steps.connect.done} title={admin ? "Connect a source" : "A source must be connected"}>
          {steps.connect.done ? (
            "A source is connected."
          ) : admin ? (
            <>
              Add a folder or Google Drive on the{" "}
              <Link href="/connectors" className="text-accent underline">
                Connectors page
              </Link>
              .
            </>
          ) : (
            "Ask your workspace admin to connect a source."
          )}
        </Item>
        <Item n={2} done={steps.sync.done} title="Wait for the first sync">
          <SyncStatus o={o} />
        </Item>
        <Item n={3} done={steps.ask.done} title="Ask a first question">
          {example ? (
            <>
              Try: <q className="font-medium text-fg">{example}</q>
              {page === "search" ? " (type it in the search box)" : ""}
            </>
          ) : (
            "Once documents are indexed, ask anything they can answer."
          )}
        </Item>
        {admin && (
          <Item n={4} done={steps.invite.done} title="Invite your teammates (optional)">
            {steps.invite.done ? (
              `${o.members} people are in this workspace.`
            ) : (
              <>
                Add members under{" "}
                <Link href="/settings" className="text-accent underline">
                  Settings
                </Link>
                .
              </>
            )}
          </Item>
        )}
      </ol>
    </section>
  );
}

function SyncStatus({ o }: { o: Onboarding }) {
  if (!o.has_connector) return <>Starts as soon as a source is connected.</>;
  const s = o.first_sync_status;
  if (s === "running")
    return (
      <span role="status">
        Syncing now… {o.documents ? `${o.documents} documents so far.` : "Documents appear as they are indexed."}
      </span>
    );
  if (s === "failed")
    return <span className="text-bad">The last sync failed{o.role === "admin" ? ": check the Connectors page and sync again." : ". Ask your admin to check it."}</span>;
  if (!o.has_documents)
    return <span role="status">{s === "completed" ? "The sync finished but nothing readable was indexed. " : "Waiting for the first sync. "}{o.role === "admin" ? "Check the connector's folder or sharing." : "Ask your admin."}</span>;
  return <>{o.documents} documents indexed and ready.</>;
}

function Item({ n, done, title, children }: { n: number; done: boolean; title: string; children: ReactNode }) {
  return (
    <li className="flex gap-3">
      <span
        aria-hidden
        className={`mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full border text-[11px] ${done ? "border-ok bg-ok/10 text-ok" : "border-border text-muted"}`}
      >
        {done ? "✓" : n}
      </span>
      <div>
        <div className="font-medium">
          {title} <span className="sr-only">{done ? "(done)" : "(to do)"}</span>
        </div>
        <div className="text-muted">{children}</div>
      </div>
    </li>
  );
}
