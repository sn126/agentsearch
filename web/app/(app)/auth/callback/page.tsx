"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { CallbackResult } from "@/components/CallbackResult";
import { PageTitle } from "@/components/ui";
import { api, MOCK, refreshSession } from "@/lib/api";
import { getSession } from "@/lib/auth";
import { mockSetSession } from "@/lib/mock";
import { callbackAction, safeReturnTo, type CallbackAction, WORKSPACE_KEY } from "@/lib/sso";

/**
 * Landing page after the IdP. The API already set the HttpOnly session cookie and sends `#ok=1&return_to=…`
 * (or `#error=…&message=…`, or `#pick=…` for Google with several workspaces). We confirm the session with
 * GET /v1/auth/session (which also loads the CSRF token) and continue.
 */
const NO_SESSION_TEXT =
  "Sign-in did not complete: this browser has no session. If cookies are blocked for this site, allow them and try again.";
const NOT_SIGNED_IN: CallbackAction = {
  kind: "error",
  code: "no_session",
  text: NO_SESSION_TEXT,
  detail: null,
};
export default function AuthCallbackPage() {
  const router = useRouter();
  const qc = useQueryClient();
  const [action, setAction] = useState<CallbackAction | null>(null);
  const done = useRef(false);

  useEffect(() => {
    if (done.current) return;
    done.current = true;
    const a = callbackAction(window.location.hash);
    // Drop the fragment (pick ticket, messages) from the address bar and history.
    window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
    if (a.kind === "ok") {
      if (a.workspace) window.localStorage.setItem(WORKSPACE_KEY, a.workspace);
      if (MOCK && a.mockSession) mockSetSession(a.mockSession);
      void refreshSession().then((csrf) => {
        // An expired session goes to the sign-in page, which explains it; no session at all is an error here.
        if (!csrf) {
          if (getSession().status === "expired") router.replace("/signin");
          else setAction(NOT_SIGNED_IN);
          return;
        }
        qc.clear();
        router.replace(a.target);
      });
    }
    setAction(a);
  }, [qc, router]);

  if (!action || action.kind === "ok")
    return (
      <div className="mx-auto max-w-lg" data-testid="callback-pending">
        <PageTitle>Signing you in…</PageTitle>
        <p className="text-sm text-muted" role="status">
          One moment.
        </p>
      </div>
    );
  if (action.kind === "pick") return <WorkspacePicker action={action} />;
  return <CallbackResult action={action} />;
}

/** Sign in with Google matched several workspaces: choose one (the ticket works once, for a few minutes). */
function WorkspacePicker({ action }: { action: Extract<CallbackAction, { kind: "pick" }> }) {
  const router = useRouter();
  const qc = useQueryClient();
  const [busy, setBusy] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const choose = async (ws: string) => {
    setBusy(ws);
    try {
      const out = await api.googleChoose(action.ticket, ws); // sets the session cookie
      window.localStorage.setItem(WORKSPACE_KEY, out.workspace);
      if (!(await refreshSession())) throw new Error(NO_SESSION_TEXT);
      qc.clear();
      router.replace(safeReturnTo(out.return_to));
    } catch (e) {
      setBusy(null);
      setFailed(e instanceof Error ? e.message : "Sign-in failed.");
    }
  };
  if (failed)
    return <CallbackResult action={{ kind: "error", code: "choose_failed", text: failed, detail: null }} />;
  return (
    <div className="mx-auto max-w-lg" data-testid="workspace-picker">
      <PageTitle sub={action.email ? <>Signed in to Google as {action.email}</> : undefined}>Choose a workspace</PageTitle>
      <ul className="card divide-y divide-border">
        {action.workspaces.map((ws) => (
          <li key={ws}>
            <button
              type="button"
              className="flex w-full items-center justify-between px-4 py-3 text-left hover:bg-accent/5 disabled:opacity-60"
              disabled={busy !== null}
              onClick={() => void choose(ws)}
            >
              <span className="font-medium">{ws}</span>
              <span className="text-xs text-muted">{busy === ws ? "Signing in…" : "Open"}</span>
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}
