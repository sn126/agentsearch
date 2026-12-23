"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { ErrorNote, PageTitle } from "@/components/ui";
import { api, API_URL, MOCK, signInWithKey, signOut as signOutSession } from "@/lib/api";
import { clearSessionExpired, useSessionExpired, useSessionKey, useSessionStatus } from "@/lib/auth";
import { googleStartUrl, SESSION_EXPIRED_TEXT, ssoStartUrl, WORKSPACE_KEY, workspaceError } from "@/lib/sso";
import type { Me } from "@/lib/types";

const schema = z.object({ key: z.string().trim().min(8, "That does not look like an API key") });

export default function SignInPage() {
  const key = useSessionKey();
  const status = useSessionStatus();
  const qc = useQueryClient();
  const me = useQuery({ queryKey: ["me", key], queryFn: api.me, enabled: !!key });
  const cfg = useQuery({ queryKey: ["signup-config"], queryFn: api.signupConfig, enabled: !key, retry: false });
  const form = useForm<z.infer<typeof schema>>({ resolver: zodResolver(schema), defaultValues: { key: "" } });

  const expired = useSessionExpired();

  // The key is exchanged for a session cookie (POST /v1/auth/session) and then forgotten: never stored.
  const onSubmit = form.handleSubmit(async ({ key }) => {
    const r = await signInWithKey(key);
    if (r === "invalid") return form.setError("key", { message: "That API key is not valid (or was revoked)." });
    if (r === "network") return form.setError("key", { message: `Cannot reach the API at ${API_URL}. Try again.` });
    qc.clear();
    form.reset();
  });

  const signOut = async () => {
    // Revoke the server-side session and clear the cookie; a failure still signs this browser out.
    await signOutSession();
    clearSessionExpired();
    qc.clear();
  };

  if (status === "unknown") return null;
  return (
    <div className="mx-auto max-w-lg">
      <PageTitle>{key ? "Signed in" : "Sign in"}</PageTitle>

      {key ? (
        <div className="card space-y-4 p-4">
          {me.isPending && <p className="text-sm text-muted">Checking…</p>}
          <ErrorNote error={me.error} />
          {me.data && (
            <>
              <dl className="grid grid-cols-[7rem_1fr] gap-y-1.5 text-sm">
                <dt className="text-muted">Email</dt>
                <dd>{me.data.email}</dd>
                <dt className="text-muted">Workspace</dt>
                <dd>{me.data.workspace ?? "—"}</dd>
                <dt className="text-muted">Role</dt>
                <dd className="capitalize">{me.data.role ?? "member"}</dd>
                <dt className="text-muted">Signed in with</dt>
                <dd data-testid="auth-kind">
                  {signedInVia(me.data)}
                  {me.data.auth === "session" && me.data.session_expires_at && (
                    <span className="text-muted"> (until {new Date(me.data.session_expires_at).toLocaleString()})</span>
                  )}
                </dd>
              </dl>
              <details className="text-xs text-muted">
                <summary className="cursor-pointer select-none">Details</summary>
                <dl className="mt-2 grid grid-cols-[7rem_1fr] gap-y-1">
                  <dt>User ID</dt>
                  <dd className="font-mono">{me.data.user_id}</dd>
                  <dt>Workspace ID</dt>
                  <dd className="font-mono">{me.data.tenant_id}</dd>
                  <dt>API</dt>
                  <dd className="font-mono">{MOCK ? "in-browser mock" : API_URL}</dd>
                  <dt>Principals</dt>
                  <dd className="flex flex-wrap gap-1">
                    {me.data.principals.map((p) => (
                      <span key={p} className="chip">
                        {p}
                      </span>
                    ))}
                  </dd>
                </dl>
              </details>
            </>
          )}
          <div className="flex gap-2">
            <Link href="/chat" className="btn btn-primary">
              Open chat
            </Link>
            <button
              type="button"
              className="btn"
              onClick={() => void signOut()}
            >
              Sign out
            </button>
          </div>
        </div>
      ) : (
        <div className="space-y-4">
          {expired && (
            <p role="alert" data-testid="session-expired" className="rounded-md border border-warn/40 bg-warn/5 px-3 py-2 text-sm">
              {SESSION_EXPIRED_TEXT}.
            </p>
          )}
          {cfg.data?.google_sign_in && (
            <>
              <GoogleSignIn />
              <div className="flex items-center gap-3 text-xs text-muted" aria-hidden>
                <span className="h-px flex-1 bg-border" />
                or use your company&apos;s single sign-on
                <span className="h-px flex-1 bg-border" />
              </div>
            </>
          )}
          <SsoSignIn />
          <div className="flex items-center gap-3 text-xs text-muted" aria-hidden>
            <span className="h-px flex-1 bg-border" />
            or use an API key
            <span className="h-px flex-1 bg-border" />
          </div>
          <form onSubmit={onSubmit} className="card space-y-3 p-4" noValidate aria-label="Sign in with an API key">
            <div>
              <label htmlFor="key" className="label">
                API key
              </label>
              <input
                id="key"
                type="password"
                autoComplete="off"
                className="input font-mono"
                placeholder={MOCK ? "any value works in mock mode, e.g. mock-key-123" : "ask_…"}
                aria-invalid={!!form.formState.errors.key}
                aria-describedby="key-help key-err"
                {...form.register("key")}
              />
              <p id="key-help" className="mt-1 text-xs text-muted">
                Ask your workspace admin for a key, or sign in with SSO. The key is exchanged for a sign-in session and is not stored in this browser.
              </p>
              {form.formState.errors.key && (
                <p id="key-err" role="alert" className="mt-1 text-xs text-bad">
                  {form.formState.errors.key.message}
                </p>
              )}
            </div>
            <div className="flex items-center gap-3">
              <button type="submit" className="btn btn-primary" disabled={form.formState.isSubmitting}>
                Sign in
              </button>
              {cfg.data?.mode === "invite" && (
                <Link href="/signup" className="text-sm text-accent underline">
                  Have an invite code? Create a workspace
                </Link>
              )}
            </div>
          </form>
        </div>
      )}
    </div>
  );
}

function signedInVia(me: Me): string {
  const via = me.signed_in_via ?? (me.auth === "session" ? "sso" : "key");
  return via === "google" ? "Google" : via === "sso" ? "Single sign-on" : "API key";
}

/** The deployment's Google client: signs in an existing member of one or more workspaces (no workspace name needed). */
function GoogleSignIn() {
  const [going, setGoing] = useState(false);
  useEffect(() => {
    const onShow = () => setGoing(false);
    window.addEventListener("pageshow", onShow);
    return () => window.removeEventListener("pageshow", onShow);
  }, []);
  return (
    <div className="card p-4">
      <button
        type="button"
        id="google-signin"
        className="btn flex w-full items-center justify-center gap-2"
        disabled={going}
        onClick={() => {
          setGoing(true);
          window.location.assign(googleStartUrl(API_URL, { mock: MOCK }));
        }}
      >
        <GoogleMark />
        {going ? "Redirecting…" : "Sign in with Google"}
      </button>
      <p className="mt-2 text-xs text-muted">For members of an existing workspace. New here? Ask your admin for an invite.</p>
    </div>
  );
}

function GoogleMark() {
  return (
    <svg aria-hidden width="16" height="16" viewBox="0 0 48 48">
      <path fill="#FFC107" d="M43.6 20.5H42V20H24v8h11.3C33.7 32.7 29.2 36 24 36c-6.6 0-12-5.4-12-12s5.4-12 12-12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 12.9 4 4 12.9 4 24s8.9 20 20 20 20-8.9 20-20c0-1.3-.1-2.4-.4-3.5z" />
      <path fill="#FF3D00" d="M6.3 14.7l6.6 4.8C14.7 15.1 19 12 24 12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 16.3 4 9.7 8.3 6.3 14.7z" />
      <path fill="#4CAF50" d="M24 44c5.2 0 9.9-2 13.4-5.2l-6.2-5.2C29.2 35.1 26.7 36 24 36c-5.2 0-9.6-3.3-11.3-7.9l-6.5 5C9.5 39.6 16.2 44 24 44z" />
      <path fill="#1976D2" d="M43.6 20.5H42V20H24v8h11.3c-.8 2.2-2.2 4.2-4.1 5.6l6.2 5.2C37 39.2 44 34 44 24c0-1.3-.1-2.4-.4-3.5z" />
    </svg>
  );
}

/** `?workspace=` in the URL wins; otherwise the workspace last used on this browser. */
function initialWorkspace(): string {
  const fromUrl = new URLSearchParams(window.location.search).get("workspace");
  return (fromUrl ?? window.localStorage.getItem(WORKSPACE_KEY) ?? "").trim().toLowerCase();
}

function SsoSignIn() {
  const [ws, setWs] = useState(initialWorkspace);
  const [error, setError] = useState<string | null>(null);
  const [going, setGoing] = useState(false);
  useEffect(() => {
    // Coming back from the IdP with the Back button restores this page from the bfcache: re-enable the button.
    const onShow = () => setGoing(false);
    window.addEventListener("pageshow", onShow);
    return () => window.removeEventListener("pageshow", onShow);
  }, []);
  return (
    <form
      className="card space-y-3 p-4"
      noValidate
      aria-label="Sign in with SSO"
      onSubmit={(e) => {
        e.preventDefault();
        const v = ws.trim().toLowerCase();
        const msg = workspaceError(v);
        setError(msg);
        if (msg) return;
        window.localStorage.setItem(WORKSPACE_KEY, v);
        setGoing(true);
        window.location.assign(ssoStartUrl(API_URL, v, { mock: MOCK, nonce: MOCK ? Date.now().toString(36) : undefined }));
      }}
    >
      <div>
        <label htmlFor="sso-workspace" className="label">
          Workspace
        </label>
        <input
          id="sso-workspace"
          name="workspace"
          autoComplete="organization"
          autoCapitalize="none"
          spellCheck={false}
          className="input font-mono"
          placeholder="acme"
          value={ws}
          onChange={(e) => setWs(e.target.value)}
          aria-invalid={!!error}
          aria-describedby="sso-help sso-err"
        />
        <p id="sso-help" className="mt-1 text-xs text-muted">
          Your workspace name. You continue at your company&apos;s identity provider.
          {MOCK && " Mock mode: any name signs in; \"expired\" gives an expired session, \"nosso\" an error."}
        </p>
        {error && (
          <p id="sso-err" role="alert" className="mt-1 text-xs text-bad">
            {error}
          </p>
        )}
      </div>
      <button type="submit" id="sso-submit" className="btn btn-primary" disabled={going}>
        {going ? "Redirecting…" : "Sign in with SSO"}
      </button>
    </form>
  );
}
