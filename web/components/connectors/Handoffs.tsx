"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { ErrorNote } from "@/components/ui";
import { api } from "@/lib/api";
import { adminTitle } from "@/lib/connect";
import { relativeTime } from "@/lib/connectors";
import type { Connector, ConnectorManifest, HandoffRow } from "@/lib/types";
import { DiagnosticsList } from "./connect-ui";

const HIDDEN_KEY = "agentsearch.connect.hiddenHandoffs";
const readHidden = (): string[] => {
  try {
    return JSON.parse(window.localStorage.getItem(HIDDEN_KEY) ?? "[]");
  } catch {
    return [];
  }
};

function HandoffItem({
  h,
  manifest,
  connectorName,
  onResume,
  onHide,
}: {
  h: HandoffRow;
  connectorName?: string;
  manifest?: ConnectorManifest;
  onResume: (kind: string, method: string) => void;
  onHide: () => void;
}) {
  const method = manifest?.methods.find((m) => m.id === h.method);
  const who = adminTitle(h.kind);
  const diag = useMutation({ mutationFn: () => api.diagnoseConnector(h.connector_id!) });
  const done = h.status === "done";
  return (
    <li className={`card space-y-2 p-4 ${done ? "border-ok/40" : "border-warn/40"}`} aria-label={`Request to your ${who}`}>
      <div className="flex flex-wrap items-center gap-2">
        <span aria-hidden className={`h-2 w-2 rounded-full ${done ? "bg-ok" : "animate-pulse bg-warn"}`} />
        <p className="font-medium">{done ? "Your admin marked this done" : `Waiting for your ${who}`}</p>
        <span className="text-xs text-muted">
          {connectorName ?? manifest?.title ?? h.kind} · {method?.handoff?.label ?? method?.label ?? h.method}
        </span>
        <span className="ml-auto text-xs text-muted">
          {done && h.completed_at ? `done ${relativeTime(h.completed_at)}` : `asked ${relativeTime(h.created_at)}, link works until ${new Date(h.expires_at).toLocaleDateString(undefined, { month: "short", day: "numeric" })}`}
        </span>
      </div>
      {h.completion_note && <p className="text-sm text-muted">Their note: “{h.completion_note}”</p>}
      {done ? (
        <div className="flex flex-wrap items-center gap-2">
          <p className="text-sm">Test the connection to confirm it works.</p>
          <div className="ml-auto flex gap-2">
            <button type="button" className="btn" onClick={onHide}>
              Hide
            </button>
            {h.connector_id ? (
              <button type="button" className="btn btn-primary" onClick={() => diag.mutate()} disabled={diag.isPending}>
                {diag.isPending ? "Testing…" : "Test connection"}
              </button>
            ) : (
              <button type="button" className="btn btn-primary" onClick={() => onResume(h.kind, h.method)}>
                Test connection
              </button>
            )}
          </div>
        </div>
      ) : (
        <p className="text-sm text-muted">
          You sent them a link with the steps. When they press “I&apos;ve done this”, it shows here. Lost the link? Create a new one from Add connector.
        </p>
      )}
      {!h.connector_id && done && (
        <p className="text-xs text-muted">The key is not saved until the connector is created: Test connection opens the form; choose the same key file again.</p>
      )}
      {diag.data && <DiagnosticsList diagnostics={diag.data.diagnostics} existing />}
      <ErrorNote error={diag.error} />
    </li>
  );
}

/** Open and recently finished "ask your admin" requests on the Connectors page. */
export function Handoffs({
  manifests,
  onResume,
  connectors,
  formOpen,
}: {
  manifests: ConnectorManifest[];
  onResume: (kind: string, method: string) => void;
  connectors: Connector[];
  /** The Add form is open and follows its own request: hide requests that are not tied to a connector. */
  formOpen: boolean;
}) {
  const list = useQuery({ queryKey: ["handoffs"], queryFn: api.listHandoffs, refetchInterval: 15_000 });
  const [hidden, setHidden] = useState<string[]>(() => (typeof window === "undefined" ? [] : readHidden()));
  // A request made before its connector existed is settled once a connector of that kind was created after it.
  const settled = (h: HandoffRow) =>
    !h.connector_id && h.status === "done" && connectors.some((c) => c.kind === h.kind && c.created_at >= (h.completed_at ?? h.created_at));
  const items = (list.data ?? []).filter(
    (h) => h.status !== "expired" && !hidden.includes(h.id) && !settled(h) && !(formOpen && !h.connector_id),
  );
  if (!items.length) return null;
  return (
    <section aria-label="Requests to your admin" className="mb-5 space-y-2">
      <h2 className="text-sm font-semibold">Requests to your admin</h2>
      <ul className="space-y-2">
        {items.map((h) => (
          <HandoffItem
            key={h.id}
            h={h}
            manifest={manifests.find((m) => m.kind === h.kind)}
            connectorName={connectors.find((c) => c.id === h.connector_id)?.name}
            onResume={onResume}
            onHide={() => {
              const next = [...hidden, h.id];
              setHidden(next);
              window.localStorage.setItem(HIDDEN_KEY, JSON.stringify(next));
            }}
          />
        ))}
      </ul>
    </section>
  );
}
