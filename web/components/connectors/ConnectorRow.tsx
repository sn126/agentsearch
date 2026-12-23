"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { ConnectorDetails } from "@/components/connectors/ConnectorDetails";
import { DiagnosticsList } from "@/components/connectors/connect-ui";
import { SyncError } from "@/components/connectors/SyncError";
import { MethodForm } from "@/components/connectors/MethodForm";
import {
  OAuthForm,
  providerName,
  startOAuth,
} from "@/components/connectors/OAuthForm";
import { ErrorNote, StatusDot } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { connectorMethod, needsReauth } from "@/lib/connect";
import {
  documentsText,
  humanCron,
  isPaused,
  isRunning,
  relativeTime,
  runSummary,
  SCHEDULES,
  syncRunSince,
} from "@/lib/connectors";
import type { Connector, ConnectorManifest, ConnectorRun } from "@/lib/types";

const POLL_MS = 1500;
const POLL_MAX = 80;

function RunResult({ run, kind }: { run: ConnectorRun; kind?: string }) {
  const failed = run.status === "failed" || (!!run.error && !isRunning(run));
  return (
    <div className="space-y-0.5 text-xs">
      <div className="flex items-center gap-2">
        <StatusDot state={run.status} />
        <span className="text-muted">
          {isRunning(run) ? "started " : "finished "}
          <time dateTime={run.finished_at ?? run.started_at}>
            {relativeTime(run.finished_at ?? run.started_at)}
          </time>
        </span>
      </div>
      {!isRunning(run) && <p className="text-muted">{runSummary(run)}</p>}
      {failed && run.error && (
        <div role="alert">
          <SyncError raw={run.error} kind={kind} count={run.errors} />
        </div>
      )}
    </div>
  );
}

export function ConnectorRow({
  c,
  admin,
  defaultRoot,
  manifest,
  highlight,
}: {
  c: Connector;
  admin: boolean;
  defaultRoot?: string | null;
  /** From `/v1/connectors/kinds`; editing and Reconnect need it. */
  manifest?: ConnectorManifest;
  /** Just connected: ring the row and bring it into view. */
  highlight?: boolean;
}) {
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const rowRef = useRef<HTMLLIElement>(null);
  useEffect(() => {
    if (highlight)
      rowRef.current?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [highlight]);
  const methodId = connectorMethod(c, manifest);
  const method = manifest?.methods.find((m) => m.id === methodId);
  const reauth = needsReauth(c);
  const reconnect = useMutation({
    mutationFn: () =>
      startOAuth({
        kind: c.kind,
        name: c.name,
        schedule_cron: c.schedule_cron ?? SCHEDULES[0].value,
        connector_id: c.id,
      }),
  });
  const diagnose = useMutation({
    mutationFn: () => api.diagnoseConnector(c.id),
  });
  const [showDiag, setShowDiag] = useState(false);
  const [showDetails, setShowDetails] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [sync, setSync] = useState<{
    phase: "starting" | "polling" | "timeout";
    run?: ConnectorRun;
  } | null>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const syncNow = useMutation({
    mutationFn: async () => {
      const previousId = c.last_run?.id ?? null;
      setSync({ phase: "starting" });
      try {
        await api.syncConnector(c.id);
      } catch (e) {
        // A sync already in flight: just follow it.
        if (!(e instanceof ApiError && e.code === "sync_running")) throw e;
      }
      for (let i = 0; i < POLL_MAX && alive.current; i++) {
        const run = syncRunSince(await api.connectorRuns(c.id), previousId);
        if (run) {
          if (!alive.current) return;
          setSync({ phase: "polling", run });
          if (!isRunning(run)) {
            await qc.invalidateQueries({ queryKey: ["connectors"] });
            return;
          }
        } else setSync({ phase: "polling" });
        await new Promise((r) => setTimeout(r, POLL_MS));
      }
      if (alive.current)
        setSync((s) => ({ ...(s ?? { phase: "timeout" }), phase: "timeout" }));
    },
    onError: () => setSync(null),
  });
  const pause = useMutation({
    mutationFn: () => api.patchConnector(c.id, { paused: !isPaused(c) }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["connectors"] }),
  });
  const del = useMutation({
    mutationFn: () => api.deleteConnector(c.id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["connectors"] }),
  });

  const paused = isPaused(c) && !reauth;
  const shown = sync?.run ?? c.last_run ?? null;
  const target = String(
    c.config.root ?? c.config.drive_id ?? c.config.impersonate ?? "",
  );
  const busy = syncNow.isPending;

  const kindTitle =
    manifest?.title ??
    (c.kind === "gdrive"
      ? "Google Drive"
      : c.kind === "files"
        ? "Files"
        : c.kind);
  const account =
    typeof c.config.account_email === "string" ? c.config.account_email : null;

  if (editing)
    return (
      <li className="card space-y-3 p-5" aria-label={`Edit ${c.name}`}>
        <h3 className="font-semibold">
          {reauth ? `Update the key for ${c.name}` : `Edit ${c.name}`}{" "}
          <span className="chip ml-1">{kindTitle}</span>
        </h3>
        {!manifest || !method ? (
          <p role="alert" className="text-sm text-bad">
            The settings for this kind of connector could not be loaded. Reload
            the page and try again.
          </p>
        ) : method.id === "oauth" ? (
          <OAuthForm
            manifest={manifest}
            method={method}
            existing={c}
            onDone={() => setEditing(false)}
            onCancel={() => setEditing(false)}
          />
        ) : (
          <MethodForm
            manifest={manifest}
            method={method}
            existing={c}
            defaultRoot={defaultRoot}
            onDone={() => setEditing(false)}
            onCancel={() => setEditing(false)}
          />
        )}
      </li>
    );

  return (
    <li
      ref={rowRef}
      className={`card space-y-2 p-4 transition-shadow ${highlight ? "ring-2 ring-ok/60" : ""} ${reauth ? "border-warn/50" : ""}`}
      aria-label={`Connector ${c.name}`}
      data-highlight={highlight ? "true" : undefined}
    >
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="font-medium">{c.name}</h3>
        <span className="chip">{kindTitle}</span>
        {reauth && (
          <span className="chip border-warn/40 text-warn">
            needs reconnecting
          </span>
        )}
        {paused && <span className="chip text-warn">paused</span>}
        {highlight && (
          <span className="chip border-ok/40 text-ok">just connected</span>
        )}
        {typeof c.documents === "number" && (
          <span className="chip">{documentsText(c.documents)}</span>
        )}
        {account && (
          <span className="truncate text-xs text-muted">
            signed in as {account}
          </span>
        )}
        {target && (
          <span
            className="truncate font-mono text-xs text-muted"
            title={target}
          >
            {target}
          </span>
        )}
      </div>
      {reauth && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-3 rounded-md border border-warn/40 bg-warn/5 px-3 py-2 text-sm"
        >
          <span>
            {methodId === "oauth" ? (
              <>
                {manifest
                  ? providerName(method ?? manifest.methods[0])
                  : "The provider"}{" "}
                access was revoked or expired, so syncing is paused.{" "}
                {admin
                  ? "Sign in again to resume; nothing else changes."
                  : "Ask a workspace admin to reconnect it."}
              </>
            ) : (
              <>
                The saved key stopped working, so syncing is paused.{" "}
                {admin
                  ? "Add a new key file to resume."
                  : "Ask a workspace admin to update the key."}
              </>
            )}
          </span>
          {admin && (
            <span className="ml-auto">
              {methodId === "oauth" ? (
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => reconnect.mutate()}
                  disabled={reconnect.isPending}
                >
                  {reconnect.isPending ? "Opening…" : "Reconnect"}
                </button>
              ) : (
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => setEditing(true)}
                >
                  Update key
                </button>
              )}
            </span>
          )}
        </div>
      )}
      <div className="grid gap-3 text-sm md:grid-cols-[1fr_1fr_auto]">
        <div>
          <p className="label">Last sync</p>
          {sync?.phase === "starting" && (
            <p className="text-xs text-muted" aria-live="polite">
              Starting sync…
            </p>
          )}
          {sync?.phase === "polling" && !sync.run && (
            <p className="text-xs text-muted" aria-live="polite">
              Waiting for the sync to start…
            </p>
          )}
          {shown ? (
            <RunResult run={shown} kind={c.kind} />
          ) : sync ? null : (
            <p className="text-xs text-muted">Never synced</p>
          )}
          {sync?.phase === "timeout" && (
            <p className="text-xs text-warn">
              Still running; check back later.
            </p>
          )}
        </div>
        <div>
          <p className="label">Schedule</p>
          <p className="text-xs">{humanCron(c.schedule_cron)}</p>
          {c.next_run_at && !paused && (
            <p className="text-xs text-muted">
              next sync {relativeTime(c.next_run_at)}
            </p>
          )}
          {paused && (
            <p className="text-xs text-muted">paused: no scheduled syncs</p>
          )}
        </div>
        <div className="flex flex-wrap items-start justify-end gap-2 md:flex-nowrap">
          {!(admin && confirming) && (
            <button
              type="button"
              className="btn"
              aria-expanded={showDetails}
              onClick={() => setShowDetails((v) => !v)}
            >
              Details
            </button>
          )}
          {admin && !confirming && (
            <>
              <button
                type="button"
                className="btn"
                onClick={() => syncNow.mutate()}
                disabled={busy}
              >
                {busy ? "Syncing…" : "Sync now"}
              </button>
              {!reauth && (
                <button
                  type="button"
                  className="btn"
                  onClick={() => pause.mutate()}
                  disabled={pause.isPending}
                >
                  {paused ? "Resume" : "Pause"}
                </button>
              )}
              <button
                type="button"
                className="btn"
                aria-expanded={showDiag}
                onClick={() => {
                  setShowDiag(true);
                  diagnose.mutate();
                }}
                disabled={diagnose.isPending}
              >
                {diagnose.isPending ? "Checking…" : "Diagnose"}
              </button>
              <button
                type="button"
                className="btn"
                onClick={() => setEditing(true)}
              >
                Edit
              </button>
              <button
                type="button"
                className="btn btn-danger"
                onClick={() => setConfirming(true)}
              >
                Delete
              </button>
            </>
          )}
        </div>
      </div>
      {showDetails && <ConnectorDetails id={c.id} name={c.name} kind={c.kind} />}
      {admin && confirming && (
        <div
          role="alertdialog"
          aria-label={`Delete ${c.name}`}
          className="flex flex-wrap items-center gap-3 rounded-md border border-bad/40 bg-bad/5 px-3 py-2 text-sm"
        >
          <span>
            Delete <b>{c.name}</b>? Its indexed documents are removed from
            search. This cannot be undone.
          </span>
          <div className="ml-auto flex gap-2">
            <button
              type="button"
              className="btn"
              onClick={() => setConfirming(false)}
            >
              Keep
            </button>
            <button
              type="button"
              className="btn btn-danger"
              onClick={() => del.mutate()}
              disabled={del.isPending}
            >
              {del.isPending ? "Deleting…" : "Delete connector"}
            </button>
          </div>
        </div>
      )}
      {showDiag && (diagnose.data || diagnose.isPending) && (
        <div
          className="rounded-md border border-border bg-surface/50 p-3"
          aria-label={`Diagnosis of ${c.name}`}
          role="region"
        >
          <div className="mb-2 flex items-center">
            <p className="text-sm font-semibold">Connection checks</p>
            <button
              type="button"
              className="ml-auto text-xs text-muted underline underline-offset-2 hover:text-fg"
              onClick={() => setShowDiag(false)}
            >
              Close
            </button>
          </div>
          {diagnose.isPending ? (
            <p role="status" className="text-sm text-muted">
              Checking with {kindTitle}…
            </p>
          ) : (
            diagnose.data && (
              <DiagnosticsList diagnostics={diagnose.data.diagnostics} existing>
                {reauth && methodId === "oauth" && admin && (
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => reconnect.mutate()}
                    disabled={reconnect.isPending}
                  >
                    Reconnect
                  </button>
                )}
              </DiagnosticsList>
            )
          )}
        </div>
      )}
      <ErrorNote
        error={
          syncNow.error ??
          pause.error ??
          del.error ??
          diagnose.error ??
          reconnect.error
        }
      />
    </li>
  );
}
