// OIDC single sign-on helpers (contract item 8): pure functions so they are unit-testable.

import { z } from "zod";
import { ApiError } from "./api";
import { BASE_PATH, stripBase, withBase } from "./basePath";
import type { SsoSave } from "./types";

export const DEFAULT_RETURN_TO = "/chat";
export const WORKSPACE_KEY = "agentsearch.workspace";

// Same rule as sign-up: 3-40 chars, ^[a-z0-9][a-z0-9-]*[a-z0-9]$.
export const workspaceSchema = z
  .string()
  .trim()
  .min(3, "At least 3 characters")
  .max(40, "At most 40 characters")
  .regex(/^[a-z0-9][a-z0-9-]*[a-z0-9]$/, "Lower-case letters, digits and hyphens; start and end with a letter or digit");

/** Error text for a workspace name, or null when it is valid. */
export function workspaceError(ws: string): string | null {
  const r = workspaceSchema.safeParse(ws);
  return r.success ? null : (r.error.issues[0]?.message ?? "Invalid workspace");
}

const DOT_SEGMENT = /(^|\/)(\.|%2e){1,2}(\/|$)/i;

/**
 * An app path ("/x", not "//host", no scheme, no backslashes or control chars); anything else -> "/chat".
 * Returned without the base path (the router adds it); under one, dot segments may not climb out of the app.
 */
export function safeReturnTo(raw: string | null | undefined, base: string = BASE_PATH): string {
  if (!raw || typeof raw !== "string") return DEFAULT_RETURN_TO;
  const p = stripBase(raw, base);
  if (base && DOT_SEGMENT.test(p.split(/[?#]/, 1)[0])) return DEFAULT_RETURN_TO;
  if (!p.startsWith("/") || p.startsWith("//") || p.includes("\\") || /[\u0000-\u001f\u007f]/.test(p)) return DEFAULT_RETURN_TO;
  return p;
}

export interface Fragment {
  /** `ok=1`: the API set the session cookie and redirected here (no token in the URL any more). */
  ok: boolean;
  /** Mock mode only: the session the simulated API "sets" (stands in for the HttpOnly cookie). */
  mock_session: string | null;
  return_to: string | null;
  error: string | null;
  message: string | null;
  /** Sign in with Google: the workspace signed in to, or a pick ticket plus the workspaces to choose from. */
  workspace: string | null;
  pick: string | null;
  email: string | null;
  workspaces: string | null;
}

/** Parse `#ok=1&return_to=...` or `#error=...&message=...` or `#pick=...` (leading "#" optional). */
export function parseFragment(hash: string): Fragment {
  const q = new URLSearchParams(hash.replace(/^#/, ""));
  const get = (k: string) => {
    const v = q.get(k);
    return v && v.trim() ? v : null;
  };
  return {
    ok: get("ok") === "1",
    mock_session: get("mock_session"),
    return_to: get("return_to"),
    error: get("error"),
    message: get("message"),
    workspace: get("workspace"),
    pick: get("pick"),
    email: get("email"),
    workspaces: get("workspaces"),
  };
}

const SSO_ERRORS: Record<string, string> = {
  sso_not_configured: "Single sign-on is not set up for this workspace. Ask your workspace admin, or sign in with an API key.",
  invalid_state: "This sign-in attempt expired or was already used. Please start again.",
  idp_error: "Your identity provider reported a problem and did not sign you in.",
  token_invalid: "The identity provider's response could not be verified. Try again, or ask your admin to check the SSO settings.",
  domain_not_allowed: "Your email domain is not allowed to sign in to this workspace.",
  email_unverified: "Your identity provider has not verified your email address, so you cannot sign in yet.",
  email_missing: "Your identity provider did not share an email address. Ask your admin to include the email claim.",
  tenant_suspended: "This workspace is suspended. Contact the operator of this deployment.",
  workspace_not_found: "There is no workspace with that name. Check the spelling and try again.",
  account_conflict: "This email is already linked to a different identity in this workspace. Ask your workspace admin.",
  account_disabled: "Your account has been deactivated by your organisation. Ask your workspace admin.",
  no_workspace: "No workspace for this Google account; ask your admin for an invite.",
  sso_required: "This workspace uses its own single sign-on. Sign in with SSO instead.",
  google_not_configured: "Sign in with Google is not set up on this deployment. Sign in with SSO or an API key.",
};

// For these codes the server's message (it names the email or workspace) is the clearest text to show.
const MESSAGE_IS_TEXT = new Set(["no_workspace", "sso_required"]);

/** Plain sentence for a callback error code. */
export const ssoErrorText = (code: string): string => SSO_ERRORS[code] ?? "Sign-in failed.";

export type CallbackAction =
  | { kind: "ok"; target: string; workspace: string | null; mockSession: string | null }
  | { kind: "pick"; ticket: string; email: string | null; workspaces: string[] }
  | { kind: "error"; code: string; text: string; detail: string | null }
  | { kind: "empty" };

/** What the /auth/callback page should do with `location.hash`. An error wins over success. */
export function callbackAction(hash: string): CallbackAction {
  const f = parseFragment(hash);
  if (f.error) {
    const text = MESSAGE_IS_TEXT.has(f.error) && f.message ? f.message : ssoErrorText(f.error);
    return { kind: "error", code: f.error, text, detail: f.message };
  }
  if (f.ok) return { kind: "ok", target: safeReturnTo(f.return_to), workspace: f.workspace, mockSession: f.mock_session };
  if (f.pick) {
    const workspaces = (f.workspaces ?? "").split(",").filter((w) => !workspaceError(w));
    if (workspaces.length) return { kind: "pick", ticket: f.pick, email: f.email, workspaces };
  }
  return { kind: "empty" };
}

/** Where the "Sign in with SSO" button sends the browser. Mock mode simulates the IdP round trip. */
export function ssoStartUrl(apiUrl: string, workspace: string, opts: { mock?: boolean; returnTo?: string; nonce?: string } = {}): string {
  if (opts.mock) {
    if (workspace === "nosso") return withBase(`/auth/callback#error=sso_not_configured&message=${encodeURIComponent("SSO is not configured")}`);
    const kind = workspace === "expired" ? "ass_expired" : "ass_mock";
    return withBase(`/auth/callback#ok=1&mock_session=${kind}${opts.nonce ?? ""}&return_to=${encodeURIComponent(opts.returnTo ?? DEFAULT_RETURN_TO)}`);
  }
  const rt = opts.returnTo ? `&return_to=${encodeURIComponent(opts.returnTo)}` : "";
  return `${apiUrl}/v1/auth/oidc/start?workspace=${encodeURIComponent(workspace)}${rt}`;
}

/** Where "Sign in with Google" sends the browser. Mock mode simulates the round trip with two workspaces. */
export function googleStartUrl(apiUrl: string, opts: { mock?: boolean; returnTo?: string } = {}): string {
  if (opts.mock) return withBase("/auth/callback#pick=mock-ticket&email=alice%40acme.test&workspaces=acme,beta");
  const rt = opts.returnTo ? `?return_to=${encodeURIComponent(opts.returnTo)}` : "";
  return `${apiUrl}/v1/auth/google/start${rt}`;
}

export const isSessionExpiredError = (e: unknown): boolean => e instanceof ApiError && e.status === 401 && e.code === "session_expired";

export const SESSION_EXPIRED_TEXT = "Your session expired, sign in again";

// ---------- Settings form ----------

export interface SsoFormState {
  issuer: string;
  client_id: string;
  client_secret: string;
  groups_claim: string;
  allowed_domains: string;
  enabled: boolean;
}

/** "a.com, B.com ,,c.com" -> ["a.com","b.com","c.com"] (lower-cased, deduplicated, leading "@" dropped). */
export const parseDomains = (s: string): string[] => [
  ...new Set(
    s
      .split(/[,\s]+/)
      .map((d) => d.trim().replace(/^@/, "").toLowerCase())
      .filter(Boolean),
  ),
];

/** https, or http only for localhost / 127.0.0.1 (mirrors the API's invalid_issuer rule). */
export function issuerError(issuer: string): string | null {
  const v = issuer.trim();
  if (!v) return "Enter the issuer URL";
  let u: URL;
  try {
    u = new URL(v);
  } catch {
    return "Enter a full URL, e.g. https://login.example.com";
  }
  if (u.protocol === "https:") return null;
  if (u.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(u.hostname)) return null;
  return "The issuer must use https (http is allowed only for localhost)";
}

export type SsoFormErrors = Partial<Record<"issuer" | "client_id", string>>;

export function validateSsoForm(f: SsoFormState): SsoFormErrors {
  const out: SsoFormErrors = {};
  const i = issuerError(f.issuer);
  if (i) out.issuer = i;
  if (!f.client_id.trim()) out.client_id = "Enter the client ID";
  return out;
}

/** PUT body: a blank secret field means "keep the stored secret" (field omitted). */
export function ssoSaveBody(f: SsoFormState): SsoSave {
  return {
    issuer: f.issuer.trim(),
    client_id: f.client_id.trim(),
    ...(f.client_secret ? { client_secret: f.client_secret } : {}),
    groups_claim: f.groups_claim.trim() || "groups",
    allowed_domains: parseDomains(f.allowed_domains),
    enabled: f.enabled,
  };
}
