"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { ErrorNote, Section } from "@/components/ui";
import { api } from "@/lib/api";
import { ssoSaveBody, validateSsoForm, type SsoFormErrors, type SsoFormState } from "@/lib/sso";
import type { SsoConfig } from "@/lib/types";

const when = (s: string | null) => (s ? new Date(s).toLocaleString() : "never");

const fromConfig = (c: SsoConfig): SsoFormState => ({
  issuer: c.issuer ?? "",
  client_id: c.client_id ?? "",
  client_secret: "",
  groups_claim: c.groups_claim || "groups",
  allowed_domains: c.allowed_domains.join(", "),
  enabled: c.configured ? c.enabled : true,
});

/** Admin tab: the workspace's OIDC identity provider (contract item 8). */
export function SsoTab() {
  const q = useQuery({ queryKey: ["sso"], queryFn: api.ssoConfig });
  // Lives here so "Saved" survives the re-mount when the first save creates the config.
  const [saved, setSaved] = useState(false);
  return (
    <Section title="Single sign-on" sub="Let people sign in through your company's OpenID Connect identity provider. API keys keep working.">
      <ErrorNote error={q.error} />
      {q.isPending && <p className="text-sm text-muted">Loading…</p>}
      {/* Re-mount when SSO is created or removed so the fields start from the server state. */}
      {q.data && <SsoForm key={String(q.data.configured)} cfg={q.data} saved={saved} setSaved={setSaved} />}
    </Section>
  );
}

function SsoForm({ cfg, saved, setSaved }: { cfg: SsoConfig; saved: boolean; setSaved: (v: boolean) => void }) {
  const qc = useQueryClient();
  const [f, setF] = useState<SsoFormState>(() => fromConfig(cfg));
  const [errs, setErrs] = useState<SsoFormErrors>({});
  const [confirmDelete, setConfirmDelete] = useState(false);
  const set = (p: Partial<SsoFormState>) => {
    setF((x) => ({ ...x, ...p }));
    setSaved(false);
  };
  const store = (c: SsoConfig) => qc.setQueryData(["sso"], c);

  const save = useMutation({
    mutationFn: () => api.saveSso(ssoSaveBody(f)),
    onSuccess: (c) => {
      store(c);
      setF((x) => ({ ...x, client_secret: "" }));
      setSaved(true);
    },
  });
  const removeSecret = useMutation({
    // Keep the saved issuer/client id (not unsaved edits); "" clears the stored secret.
    mutationFn: () => api.saveSso({ issuer: cfg.issuer ?? "", client_id: cfg.client_id ?? "", client_secret: "" }),
    onSuccess: store,
  });
  const test = useMutation({ mutationFn: () => api.testSso(f.issuer.trim() || undefined) });
  const del = useMutation({
    mutationFn: () => api.deleteSso(),
    onSuccess: () => {
      setConfirmDelete(false);
      setSaved(false);
      qc.invalidateQueries({ queryKey: ["sso"] });
    },
  });

  return (
    <div className="space-y-4">
      <div className="card space-y-2 p-4 text-sm">
        <p>
          Status:{" "}
          <span data-testid="sso-status" className="chip">
            {!cfg.configured ? "not configured" : cfg.enabled ? "enabled" : "disabled"}
          </span>
          {cfg.updated_at && <span className="ml-2 text-xs text-muted">updated {when(cfg.updated_at)}</span>}
        </p>
        <CopyField id="sso-redirect-uri" label="Redirect URI" help="Register this as the redirect (callback) URI of the app at your identity provider." value={cfg.redirect_uri} />
        <CopyField id="sso-sign-in-url" label="Sign-in link" help="Share this with your team: it opens sign-in with this workspace filled in." value={cfg.sign_in_url} />
      </div>

      <form
        className="card grid gap-3 p-4 md:grid-cols-2"
        noValidate
        aria-label="Single sign-on settings"
        onSubmit={(e) => {
          e.preventDefault();
          const v = validateSsoForm(f);
          setErrs(v);
          if (Object.keys(v).length === 0) save.mutate();
        }}
      >
        <div className="md:col-span-2">
          <label htmlFor="sso-issuer" className="label">Issuer URL</label>
          <input
            id="sso-issuer"
            className="input font-mono text-xs"
            placeholder="https://login.example.com/realms/acme"
            value={f.issuer}
            onChange={(e) => set({ issuer: e.target.value })}
            aria-invalid={!!errs.issuer}
          />
          {errs.issuer && <p role="alert" className="mt-1 text-xs text-bad">{errs.issuer}</p>}
        </div>
        <div>
          <label htmlFor="sso-client-id" className="label">Client ID</label>
          <input id="sso-client-id" className="input font-mono text-xs" value={f.client_id} onChange={(e) => set({ client_id: e.target.value })} aria-invalid={!!errs.client_id} />
          {errs.client_id && <p role="alert" className="mt-1 text-xs text-bad">{errs.client_id}</p>}
        </div>
        <div>
          <label htmlFor="sso-client-secret" className="label">Client secret</label>
          <input
            id="sso-client-secret"
            type="password"
            autoComplete="new-password"
            className="input font-mono text-xs"
            placeholder={cfg.client_secret_set ? "•••• set; leave blank to keep" : "not set"}
            value={f.client_secret}
            onChange={(e) => set({ client_secret: e.target.value })}
          />
          <p className="mt-1 flex items-center gap-2 text-xs text-muted">
            <span data-testid="sso-secret-state">{cfg.client_secret_set ? "A secret is stored. It is never shown." : "No secret stored (public client)."}</span>
            {cfg.client_secret_set && (
              <button type="button" id="sso-remove-secret" className="text-bad underline" onClick={() => removeSecret.mutate()} disabled={removeSecret.isPending}>
                {removeSecret.isPending ? "Removing…" : "Remove secret"}
              </button>
            )}
          </p>
        </div>
        <div>
          <label htmlFor="sso-groups-claim" className="label">Groups claim</label>
          <input id="sso-groups-claim" className="input font-mono text-xs" placeholder="groups" value={f.groups_claim} onChange={(e) => set({ groups_claim: e.target.value })} />
          <p className="mt-1 text-xs text-muted">ID-token claim whose values become the person&apos;s groups at each sign-in.</p>
        </div>
        <div>
          <label htmlFor="sso-domains" className="label">Allowed email domains <span className="font-normal">(comma separated)</span></label>
          <input id="sso-domains" className="input font-mono text-xs" placeholder="acme.com, acme.co.uk" value={f.allowed_domains} onChange={(e) => set({ allowed_domains: e.target.value })} />
          <p className="mt-1 text-xs text-muted">Leave empty to allow any email the identity provider vouches for.</p>
        </div>
        <label className="flex items-center gap-2 text-sm md:col-span-2">
          <input id="sso-enabled" type="checkbox" checked={f.enabled} onChange={(e) => set({ enabled: e.target.checked })} />
          Enabled (people can sign in with SSO)
        </label>
        <div className="flex flex-wrap items-center gap-2 md:col-span-2">
          <button type="submit" id="sso-save" className="btn btn-primary" disabled={save.isPending}>
            {save.isPending ? "Saving…" : "Save"}
          </button>
          <button type="button" id="sso-test" className="btn" onClick={() => test.mutate()} disabled={test.isPending}>
            {test.isPending ? "Testing…" : "Test connection"}
          </button>
          <span role="status" className="text-xs text-ok">{saved ? "Saved" : ""}</span>
        </div>
      </form>

      <ErrorNote error={save.error ?? removeSecret.error ?? test.error ?? del.error} />

      {test.data && (
        <div className="card p-4" data-testid="sso-test-results">
          <p className={`mb-2 text-sm font-medium ${test.data.ok ? "text-ok" : "text-bad"}`}>
            {test.data.ok ? "Connection works" : "Connection failed"} <span className="font-mono text-xs text-muted">{test.data.issuer}</span>
          </p>
          <ul className="space-y-1 text-sm">
            {test.data.checks.map((c) => (
              <li key={c.name} data-check={c.name} data-ok={c.ok} className="flex gap-2">
                <span className={`chip ${c.ok ? "border-ok/40 text-ok" : "border-bad/40 text-bad"}`}>{c.ok ? "ok" : "fail"}</span>
                <span className="font-mono text-xs">{c.name}</span>
                <span className="text-muted">{c.detail}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {cfg.configured && (
        <div className="flex flex-wrap items-center gap-2">
          {confirmDelete ? (
            <span className="inline-flex flex-wrap items-center gap-2" role="group" aria-label="Confirm removing SSO">
              <span className="text-xs text-bad">Remove SSO? People can no longer sign in with it; existing sessions keep working until they expire.</span>
              <button type="button" id="sso-delete-confirm" className="btn btn-danger" onClick={() => del.mutate()} disabled={del.isPending}>
                {del.isPending ? "Removing…" : "Yes, remove SSO"}
              </button>
              <button type="button" className="btn" onClick={() => setConfirmDelete(false)}>Cancel</button>
            </span>
          ) : (
            <button type="button" id="sso-delete" className="btn btn-danger" onClick={() => setConfirmDelete(true)}>
              Remove SSO
            </button>
          )}
        </div>
      )}
    </div>
  );
}

/** Read-only value with a Copy button; falls back to selecting the text when the clipboard is unavailable. */
function CopyField({ id, label, help, value }: { id: string; label: string; help: string; value: string }) {
  const ref = useRef<HTMLInputElement>(null);
  const [state, setState] = useState<"idle" | "copied" | "manual">("idle");
  const fallback = () => {
    ref.current?.focus();
    ref.current?.select();
    setState("manual");
  };
  return (
    <div>
      <label htmlFor={id} className="label">{label}</label>
      <div className="flex items-center gap-2">
        <input id={id} ref={ref} readOnly className="input font-mono text-xs" value={value} onFocus={(e) => e.currentTarget.select()} />
        <button
          type="button"
          className="btn"
          aria-label={`Copy ${label.toLowerCase()}`}
          onClick={() => {
            if (!navigator.clipboard?.writeText) return fallback();
            navigator.clipboard.writeText(value).then(() => setState("copied"), fallback);
          }}
        >
          {state === "copied" ? "Copied" : "Copy"}
        </button>
      </div>
      <p className="mt-1 text-xs text-muted">
        {help}
        <span role="status">{state === "manual" ? " Selected: press Ctrl+C (or Cmd+C) to copy." : ""}</span>
      </p>
    </div>
  );
}
