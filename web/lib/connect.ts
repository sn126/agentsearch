// Pure helpers for the connect framework.
// Everything here is plain data in, plain data out, so it is unit-tested without a browser.

import { GITHUB_URL } from "./brand";
import type {
  Connector,
  ConnectorManifest,
  Diagnostic,
  DiagnosticStatus,
  ManifestField,
  ManifestMethod,
  ManifestStep,
} from "./types";

/** Where the operator learns to set up Google sign-in (shown on a disabled oauth method). */
export const OAUTH_RUNBOOK_URL = `${GITHUB_URL}/blob/main/docs/google-setup.md`;

export const UNRESOLVED_NOTE = "available after you add the key file";

// ---------- placeholders ----------

/** A value at a dotted path of parsed field values (`service_account_json.client_id`). */
export function lookupPath(values: Record<string, unknown>, path: string): string | undefined {
  let cur: unknown = values;
  for (const part of path.split(".")) {
    if (!cur || typeof cur !== "object" || Array.isArray(cur)) return undefined;
    cur = (cur as Record<string, unknown>)[part];
  }
  if (typeof cur === "string") return cur.trim() ? cur : undefined;
  if (typeof cur === "number" || typeof cur === "boolean") return String(cur);
  return undefined;
}

/** Resolves `{field.path}` and `{@scopes}`; any other `{@name}` looks up `@name` in `values` (handoff values). */
export type Lookup = (path: string) => string | undefined;

export function makeLookup(values: Record<string, unknown>, scopes?: string[]): Lookup {
  return (path) => {
    if (path === "@scopes") {
      if (scopes?.length) return scopes.join(",");
      return lookupPath(values, path) ?? (typeof values["@scopes"] === "string" ? (values["@scopes"] as string) : undefined);
    }
    // Handoff values arrive flat, keyed by the full path.
    const flat = values[path];
    if (typeof flat === "string" && flat) return flat;
    return lookupPath(values, path);
  };
}

const PLACEHOLDER = /\{(@?[A-Za-z0-9_.-]+)\}/g;

/** The placeholders a template names, e.g. `["service_account_json.project_id"]`. */
export function placeholders(template: string | undefined): string[] {
  if (!template) return [];
  return [...template.matchAll(PLACEHOLDER)].map((m) => m[1]);
}

/** Fills a template; `null` when any placeholder has no value yet. URL templates are encoded per value. */
export function resolveTemplate(template: string, lookup: Lookup, opts: { url?: boolean } = {}): string | null {
  let missing = false;
  const out = template.replace(PLACEHOLDER, (_, name: string) => {
    const v = lookup(name);
    if (v === undefined) {
      missing = true;
      return "";
    }
    return opts.url ? encodeURIComponent(v) : v;
  });
  return missing ? null : out;
}

export interface StepView {
  text: string;
  url?: string;
  copy?: string;
  /** Some placeholder had no value yet: show the text only, with UNRESOLVED_NOTE. */
  unresolved: boolean;
}

/** A step ready to render. An unresolved step keeps its text and drops the link and copy value. */
export function stepView(step: ManifestStep, lookup: Lookup): StepView {
  const text = resolveTemplate(step.text, lookup);
  const url = step.url ? resolveTemplate(step.url, lookup, { url: true }) : undefined;
  const copy = step.copy ? resolveTemplate(step.copy, lookup) : undefined;
  const unresolved = text === null || url === null || copy === null;
  if (unresolved) return { text: text ?? step.text.replace(PLACEHOLDER, (_, n: string) => (n.endsWith("project_id") ? "your project" : "…")), unresolved: true };
  return { text: text!, url: url ?? undefined, copy: copy ?? undefined, unresolved: false };
}

/** Only https links leave the app (the manifest build check enforces it; this guards the browser too). */
export const safeUrl = (u: string | undefined) =>
  u && (/^https:\/\//i.test(u) || /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?\//i.test(u)) ? u : undefined;

// ---------- files and fields ----------

export type ParseResult =
  | { ok: true; value: unknown; summary: string | null }
  | { ok: false; error: string };

/** Parses a file/secret field's text and checks it against `expect`, naming what is wrong in plain words. */
export function parseFieldText(text: string, field: Pick<ManifestField, "parse" | "expect" | "label">): ParseResult {
  const raw = text.trim();
  if (!raw) return { ok: false, error: "The file is empty." };
  if (field.parse !== "json") return { ok: true, value: raw, summary: null };
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return { ok: false, error: "This is not a JSON file. Choose the .json key file Google downloaded." };
  }
  if (!value || typeof value !== "object" || Array.isArray(value))
    return { ok: false, error: "This JSON file does not hold a key. Choose the .json key file Google downloaded." };
  const o = value as Record<string, unknown>;
  const exp = field.expect;
  if (exp?.type && o.type !== exp.type) {
    const want = exp.type.replace(/_/g, " ");
    if (o.web || o.installed)
      return { ok: false, error: `This is an OAuth client file, not a ${want} key. Create a key on the service account's Keys tab instead.` };
    if (typeof o.type === "string")
      return { ok: false, error: `This file is a "${o.type.replace(/_/g, " ")}" file, not a ${want} key.` };
    return { ok: false, error: `This is not a ${want} key file. Choose the JSON key from the service account's Keys tab.` };
  }
  const missing = (exp?.has ?? []).filter((k) => typeof o[k] !== "string" || !(o[k] as string).trim());
  if (missing.length)
    return { ok: false, error: `This key file is missing ${missing.join(", ")}. Download a new JSON key and choose it here.` };
  return { ok: true, value, summary: keySummary(o) };
}

/** One line about a parsed key, never including the private key. */
export function keySummary(o: Record<string, unknown>): string | null {
  const email = typeof o.client_email === "string" ? o.client_email : null;
  const project = typeof o.project_id === "string" ? o.project_id : null;
  if (!email && !project) return null;
  return [email, project && `project ${project}`].filter(Boolean).join(", ");
}

export const isSecretField = (f: Pick<ManifestField, "type">) => f.type === "secret" || f.type === "file";

const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** Inline error for a plain field, or null. */
export function fieldError(f: ManifestField, value: string): string | null {
  const v = value.trim();
  if (!v) return f.required ? `Enter ${f.label.toLowerCase()}` : null;
  if (f.type === "email" && !EMAIL.test(v)) return "Enter an email address, like name@yourcompany.com";
  return null;
}

/** The project id the next-steps panel is about, from any parsed field value. */
export function projectIdOf(values: Record<string, unknown>): string | null {
  for (const v of Object.values(values))
    if (v && typeof v === "object" && typeof (v as Record<string, unknown>).project_id === "string") return (v as { project_id: string }).project_id;
  return null;
}

/** API config from form values: empty optional fields are left out. */
export function buildConfig(fields: ManifestField[], values: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const f of fields) {
    const v = values[f.key];
    if (v === undefined || v === null) continue;
    if (typeof v === "string") {
      if (v.trim()) out[f.key] = v.trim();
    } else out[f.key] = v;
  }
  return out;
}

/** Handoff values: the method's allow-listed paths that resolve now. */
export function handoffValues(method: ManifestMethod, lookup: Lookup): Record<string, string> {
  const out: Record<string, string> = {};
  for (const path of method.handoff?.values ?? []) {
    const v = lookup(path);
    if (v !== undefined) out[path] = v;
  }
  return out;
}

/** Labels for handoff values on the public page (`service_account_json.client_id` → "Client ID"). */
export function valueLabel(path: string): string {
  if (path === "@scopes") return "OAuth scopes";
  const last = path.split(".").pop() ?? path;
  if (last === "client_id") return "Client ID";
  if (last === "client_email") return "Service account email";
  if (last === "project_id") return "Project ID";
  return last.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
}

// ---------- methods ----------

/** Recommended first, then the manifest's order. */
export function orderedMethods(m: ConnectorManifest): ManifestMethod[] {
  return m.methods.map((x, i) => ({ x, i })).sort((a, b) => Number(b.x.recommended) - Number(a.x.recommended) || a.i - b.i).map((o) => o.x);
}

export const isMethodAvailable = (m: ManifestMethod) => m.available !== false;

export function unavailableText(m: ManifestMethod): string {
  const who = m.provider === "google" || /google/i.test(m.label) ? "Google sign-in" : `${m.label}`;
  return m.unavailable_reason === "operator_not_configured" || !m.unavailable_reason
    ? `Your operator has not set up ${who} yet.`
    : `${m.label} is not available: ${m.unavailable_reason.replace(/_/g, " ")}.`;
}

/** How an existing connector was connected: an `oauth` config blob means sign-in, otherwise fields. */
export function connectorMethod(c: Pick<Connector, "config">, manifest?: ConnectorManifest): string {
  if (c.config && "oauth" in c.config) return "oauth";
  return manifest?.methods.find((m) => m.id !== "oauth")?.id ?? "credentials";
}

export const needsReauth = (c: Pick<Connector, "status">) => c.status === "needs_reauth";

/** Who to wait for on a handoff, in plain words. */
export function adminTitle(kind: string): string {
  return kind === "gdrive" ? "Google Workspace admin" : "admin";
}

// ---------- diagnostics ----------

export type ChecklistState = "idle" | "ok" | "fail" | "pending";

/** Overall state of a checklist: any fail wins, then pending; ok needs every check ok or skipped. */
export function checklistState(d: Diagnostic[] | undefined | null): ChecklistState {
  if (!d || d.length === 0) return "idle";
  if (d.some((x) => x.status === "fail")) return "fail";
  if (d.some((x) => x.status === "pending")) return "pending";
  return "ok";
}

export const STATUS_TEXT: Record<DiagnosticStatus, string> = {
  ok: "Passed",
  fail: "Failed",
  pending: "Waiting for Google",
  skipped: "Skipped",
};

/** The one-line summary announced after Test connection. */
export function checklistSummary(d: Diagnostic[], existing = false): string {
  const s = checklistState(d);
  if (s === "ok") return existing ? "All checks passed. The connector can reach its source." : "All checks passed. You can create the connector.";
  if (s === "pending") return "Almost there: Google has not finished authorizing the key. Test again in a few minutes.";
  if (s === "fail") {
    const f = d.find((x) => x.status === "fail")!;
    return `Check failed: “${f.label}”. Fix it below, then test again.`;
  }
  return "";
}

// ---------- OAuth return ----------

const CONNECT_ERRORS: Record<string, string> = {
  access_denied: "Google sign-in was cancelled, so nothing was connected.",
  invalid_state: "The sign-in link expired or was already used. Start again.",
  exchange_failed: "Google did not accept the sign-in. Try again; if it keeps failing, ask your operator to check the Google sign-in setup.",
  no_refresh_token:
    "Google did not grant lasting access. Try again and make sure you allow access; if you connected before, remove the app at myaccount.google.com/permissions first.",
  diagnose_failed: "You signed in, but the account cannot read Drive yet. Try again, or use a service account key.",
};

export function connectErrorText(code: string): string {
  return CONNECT_ERRORS[code] ?? `Connecting failed (${code}). Try again.`;
}

/** A sign-in attempt remembered across the redirect (never secrets) so Try again can restart it. */
export interface OAuthAttempt {
  kind: string;
  name: string;
  schedule_cron: string;
  connector_id?: string;
}
export const OAUTH_ATTEMPT_KEY = "agentsearch.connect.oauthAttempt";
