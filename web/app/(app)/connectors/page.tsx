"use client";

import { useQuery } from "@tanstack/react-query";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useRef, useState } from "react";
import { AddConnector, type AddStart } from "@/components/connectors/AddConnector";
import { ConnectorRow } from "@/components/connectors/ConnectorRow";
import { Handoffs } from "@/components/connectors/Handoffs";
import { startOAuth } from "@/components/connectors/OAuthForm";
import { ErrorNote, PageTitle, RequireKey } from "@/components/ui";
import { api } from "@/lib/api";
import { useSessionKey } from "@/lib/auth";
import { connectErrorText, OAUTH_ATTEMPT_KEY, type OAuthAttempt } from "@/lib/connect";
import { isAdmin } from "@/lib/signup";

export default function ConnectorsPage() {
  return (
    <RequireKey feature="connectors">
      <Suspense fallback={<p className="text-sm text-muted">Loading…</p>}>
        <Connectors />
      </Suspense>
    </RequireKey>
  );
}

type Return =
  | { kind: "connected"; id: string; attempt: OAuthAttempt | null; created?: boolean }
  | { kind: "error"; code: string; attempt: OAuthAttempt | null };

const readAttempt = (): OAuthAttempt | null => {
  try {
    const raw = window.sessionStorage.getItem(OAUTH_ATTEMPT_KEY);
    return raw ? (JSON.parse(raw) as OAuthAttempt) : null;
  } catch {
    return null;
  }
};

/** `?connected=<id>` / `?connect_error=<code>` from the OAuth callback, read once and then dropped from the URL. */
function useOAuthReturn(): [Return | null, (r: Return | null) => void] {
  const params = useSearchParams();
  const router = useRouter();
  const path = usePathname();
  const connected = params.get("connected");
  const error = params.get("connect_error");
  const [ret, setRet] = useState<Return | null>(null);
  if ((connected || error) && !ret) {
    // Derived from the URL during render (no effect round trip); the effect below clears the URL.
    const attempt = typeof window === "undefined" ? null : readAttempt();
    setRet(connected ? { kind: "connected", id: connected, attempt } : { kind: "error", code: error!, attempt });
  }
  useEffect(() => {
    if (!connected && !error) return;
    if (connected) window.sessionStorage.removeItem(OAUTH_ATTEMPT_KEY);
    router.replace(path, { scroll: false });
  }, [connected, error, path, router]);
  return [ret, setRet];
}

export function Connectors() {
  const key = useSessionKey();
  const me = useQuery({ queryKey: ["me", key], queryFn: api.me, enabled: !!key });
  const list = useQuery({
    queryKey: ["connectors", key],
    queryFn: api.listConnectors,
    // Keep status fresh while anything is syncing.
    refetchInterval: (q) => (q.state.data?.connectors.some((c) => c.last_run?.status === "running") ? 3000 : 30_000),
  });
  const kinds = useQuery({ queryKey: ["connector-kinds", key], queryFn: api.connectorKinds, staleTime: 5 * 60_000 });
  const [adding, setAdding] = useState<AddStart | null>(null);
  const [ret, setRet] = useOAuthReturn();
  const clearRet = () => setRet(null);
  const [retrying, setRetrying] = useState(false);
  const bannerRef = useRef<HTMLDivElement>(null);
  const addRef = useRef<HTMLDivElement>(null);
  const admin = isAdmin(me.data);
  const items = list.data?.connectors ?? [];
  const manifests = kinds.data ?? [];
  const connected = ret?.kind === "connected" ? items.find((c) => c.id === ret.id) : undefined;

  useEffect(() => {
    if (ret?.kind === "error") bannerRef.current?.focus();
  }, [ret]);

  const open = (start: AddStart) => {
    setAdding(start);
    requestAnimationFrame(() => addRef.current?.scrollIntoView({ block: "nearest" }));
  };
  const tryAgain = async () => {
    if (ret?.kind !== "error") return;
    const a = ret.attempt;
    if (a?.connector_id) {
      setRetrying(true);
      await startOAuth(a).catch(() => setRetrying(false));
      return;
    }
    clearRet();
    open({ kind: a?.kind ?? "gdrive", method: "oauth", name: a?.name });
  };

  return (
    <>
      <div className="flex items-start">
        <PageTitle sub={admin ? "Sources indexed for search. Syncs run on a schedule or on demand." : "Sources indexed for search. Only admins can change connectors."}>
          Connectors
        </PageTitle>
        {admin && !adding && (
          <button type="button" className="btn btn-primary ml-auto" onClick={() => open({})}>
            Add connector
          </button>
        )}
      </div>

      {ret?.kind === "connected" && (
        <div role="status" className="mb-4 flex flex-wrap items-center gap-3 rounded-md border border-ok/40 bg-ok/5 px-3 py-2 text-sm">
          <span>
            <span className="font-medium text-ok">{ret.attempt?.connector_id ? "Reconnected" : ret.created ? "Created" : "Connected"}</span>
            {connected ? (
              <>
                : <span className="font-medium">{connected.name}</span>.{" "}
                {ret.attempt?.connector_id
                  ? "Syncing resumes on its schedule."
                  : ret.created
                    ? "Documents show up in search after the first sync; use Sync now to start it right away."
                    : "The first sync has started; documents show up in search as they are indexed."}
              </>
            ) : (
              ". The first sync has started."
            )}
          </span>
          <button type="button" className="ml-auto text-xs text-muted underline underline-offset-2 hover:text-fg" onClick={clearRet}>
            Dismiss
          </button>
        </div>
      )}
      {ret?.kind === "error" && (
        <div ref={bannerRef} tabIndex={-1} role="alert" className="mb-4 flex flex-wrap items-center gap-3 rounded-md border border-bad/40 bg-bad/5 px-3 py-2 text-sm outline-none">
          <span>
            <span className="font-medium text-bad">Not connected. </span>
            {connectErrorText(ret.code)}
          </span>
          <span className="ml-auto flex gap-2">
            <button type="button" className="btn" onClick={clearRet}>
              Dismiss
            </button>
            {admin && (
              <button type="button" className="btn btn-primary" onClick={tryAgain} disabled={retrying}>
                {retrying ? "Opening…" : "Try again"}
              </button>
            )}
          </span>
        </div>
      )}

      <ErrorNote error={list.error} />
      {!admin && me.isSuccess && (
        <p role="note" className="mb-4 rounded-md border border-border bg-surface px-3 py-2 text-sm text-muted">
          Read-only view: ask a workspace admin to add, edit, pause, sync or delete connectors.
        </p>
      )}
      {admin && manifests.length > 0 && <Handoffs manifests={manifests} connectors={items} formOpen={!!adding} onResume={(kind, method) => open({ kind, method })} />}
      {adding && admin && (
        <div ref={addRef} className="mb-5 scroll-mt-16">
          {kinds.isPending ? (
            <p className="card p-4 text-sm text-muted">Loading sources…</p>
          ) : kinds.error ? (
            <ErrorNote error={kinds.error} />
          ) : (
            <AddConnector
              key={JSON.stringify(adding)}
              manifests={manifests}
              defaultRoot={list.data?.default_files_root}
              start={adding}
              onDone={(id) => {
                setAdding(null);
                if (id) setRet({ kind: "connected", id, attempt: null, created: true });
              }}
              onCancel={() => setAdding(null)}
            />
          )}
        </div>
      )}
      {list.isPending ? (
        <p className="text-sm text-muted">Loading…</p>
      ) : items.length === 0 ? (
        <div className="card p-6 text-sm text-muted">
          No connectors yet.{admin ? " Add one to start indexing documents." : " An admin can add one."}
        </div>
      ) : (
        <ul className="space-y-3" aria-label="Connectors">
          {items.map((c) => (
            <ConnectorRow
              key={c.id}
              c={c}
              admin={admin}
              defaultRoot={list.data?.default_files_root}
              manifest={manifests.find((m) => m.kind === c.kind)}
              highlight={ret?.kind === "connected" && ret.id === c.id}
            />
          ))}
        </ul>
      )}
    </>
  );
}
