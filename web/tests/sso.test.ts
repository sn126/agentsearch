import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { CallbackResult } from "@/components/CallbackResult";
import { ErrorNote, SessionExpiredNote } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { normaliseAudit } from "@/lib/audit";
import {
  callbackAction,
  isSessionExpiredError,
  issuerError,
  parseDomains,
  parseFragment,
  googleStartUrl,
  safeReturnTo,
  ssoSaveBody,
  ssoStartUrl,
  validateSsoForm,
  workspaceError,
  type SsoFormState,
} from "@/lib/sso";
import { AUDIT_ACTIONS } from "@/lib/types";

const store = new Map<string, string>();
const session = new Map<string, string>();
const mapStorage = (m: Map<string, string>) => ({
  getItem: (k: string) => m.get(k) ?? null,
  setItem: (k: string, v: string) => void m.set(k, v),
  removeItem: (k: string) => void m.delete(k),
});

beforeAll(() => {
  vi.stubGlobal("window", { localStorage: mapStorage(store), sessionStorage: mapStorage(session), location: { origin: "http://localhost:3000" } });
});

/** The api module in mock mode, signed in with `key`. */
async function apiAs(key: string) {
  vi.stubEnv("NEXT_PUBLIC_MOCK", "1");
  vi.resetModules();
  store.set("agentsearch.mock.cookie", key);
  session.clear();
  return (await import("@/lib/api")).api;
}

describe("callback fragment parsing", () => {
  it("reads ok and return_to (no token in the URL any more)", () => {
    expect(parseFragment("#ok=1&return_to=%2Fsearch%3Fq%3D1")).toMatchObject({ ok: true, return_to: "/search?q=1", error: null, message: null, pick: null });
    expect(parseFragment("#token=ass_abc")).not.toHaveProperty("token");
  });
  it("reads error and message", () => {
    const f = parseFragment("#error=domain_not_allowed&message=example.org%20is%20not%20allowed");
    expect(f.error).toBe("domain_not_allowed");
    expect(f.message).toBe("example.org is not allowed");
    expect(f.ok).toBe(false);
  });
  it("tolerates a missing leading #", () => {
    expect(parseFragment("ok=1").ok).toBe(true);
  });
});

describe("safe return_to", () => {
  it.each(["/chat", "/search?q=x", "/settings#audit", "/"])("keeps %j", (p) => expect(safeReturnTo(p)).toBe(p));
  it.each([null, undefined, "", "//evil.com", "//evil.com/chat", "https://evil.com", "javascript:alert(1)", "chat", "/\\evil.com", "/\tx", " /chat"])(
    "rejects %j",
    (p) => expect(safeReturnTo(p as string)).toBe("/chat"),
  );
});

describe("callback page logic", () => {
  it("ok=1 (the cookie is set) goes to return_to", () => {
    expect(callbackAction("#ok=1&return_to=/research")).toEqual({ kind: "ok", target: "/research", workspace: null, mockSession: null });
  });
  it("a legacy #token fragment is ignored (no token is ever taken from the URL)", () => {
    expect(callbackAction("#token=ass_abc&return_to=/research")).toEqual({ kind: "empty" });
  });
  it("defaults to /chat and drops an unsafe target", () => {
    expect(callbackAction("#ok=1")).toMatchObject({ target: "/chat" });
    expect(callbackAction("#ok=1&return_to=%2F%2Fevil.com")).toMatchObject({ kind: "ok", target: "/chat" });
    expect(callbackAction("#ok=1&return_to=javascript%3Aalert(1)")).toMatchObject({ target: "/chat" });
  });
  it("maps error codes to plain sentences", () => {
    const a = callbackAction("#error=invalid_state&message=state%20expired");
    expect(a).toMatchObject({ kind: "error", code: "invalid_state", detail: "state expired" });
    expect(a.kind === "error" && a.text).toMatch(/expired or was already used/);
    for (const code of ["sso_not_configured", "idp_error", "token_invalid", "domain_not_allowed", "email_unverified", "email_missing", "tenant_suspended", "workspace_not_found"]) {
      const t = callbackAction(`#error=${code}`);
      expect(t.kind === "error" && t.text).not.toBe("Sign-in failed.");
    }
    expect(callbackAction("#error=weird")).toMatchObject({ kind: "error", text: "Sign-in failed." });
  });
  it("Sign in with Google: workspace, picker and server-worded errors", () => {
    expect(callbackAction("#ok=1&return_to=/chat&workspace=acme")).toMatchObject({ kind: "ok", workspace: "acme" });
    expect(callbackAction("#pick=t1&email=a%40x.com&workspaces=acme,beta,BAD%20WS")).toEqual({
      kind: "pick",
      ticket: "t1",
      email: "a@x.com",
      workspaces: ["acme", "beta"],
    });
    expect(callbackAction("#pick=t1&workspaces=")).toEqual({ kind: "empty" });
    expect(callbackAction("#error=no_workspace&message=No%20workspace%20for%20a%40x.com%3B%20ask")).toMatchObject({
      kind: "error",
      text: "No workspace for a@x.com; ask",
    });
    expect(callbackAction("#error=no_workspace")).toMatchObject({ text: expect.stringMatching(/ask your admin for an invite/) });
    expect(googleStartUrl("https://api.test", { returnTo: "/research" })).toBe("https://api.test/v1/auth/google/start?return_to=%2Fresearch");
    expect(googleStartUrl("https://api.test")).toBe("https://api.test/v1/auth/google/start");
  });
  it("an error wins over ok; nothing at all is the empty state", () => {
    expect(callbackAction("#error=idp_error&ok=1").kind).toBe("error");
    expect(callbackAction("")).toEqual({ kind: "empty" });
    expect(callbackAction("#return_to=/chat")).toEqual({ kind: "empty" });
  });
  it("renders the error and empty states with a way back", () => {
    const err = renderToStaticMarkup(createElement(CallbackResult, { action: { kind: "error", code: "domain_not_allowed", text: "Your email domain is not allowed to sign in to this workspace.", detail: null } }));
    expect(err).toContain("Sign-in failed");
    expect(err).toContain("Your email domain is not allowed");
    expect(err).toContain("Back to sign in");
    const empty = renderToStaticMarkup(createElement(CallbackResult, { action: { kind: "empty" } }));
    expect(empty).toContain("Nothing to sign in with");
  });
});

describe("expired session", () => {
  const expired = new ApiError(401, "session_expired", "your session has expired; sign in again");
  it("ErrorNote shows the expired-session message", () => {
    const html = renderToStaticMarkup(createElement(ErrorNote, { error: expired }));
    expect(html).toContain("Your session expired, sign in again");
    expect(html).toContain('href="/signin"');
    expect(renderToStaticMarkup(createElement(SessionExpiredNote))).toContain("Your session expired, sign in again");
  });
  it("a generic 401 does not", () => {
    const html = renderToStaticMarkup(createElement(ErrorNote, { error: new ApiError(401, "unauthenticated", "Missing or invalid API key") }));
    expect(html).not.toContain("Your session expired");
    expect(html).toContain("Missing or invalid API key");
    expect(isSessionExpiredError(new ApiError(403, "session_expired", "x"))).toBe(false);
  });
  it("a 401 session_expired marks the session expired until the next sign-in", async () => {
    const api = await apiAs("ass_expired_abc");
    const auth = await import("@/lib/auth");
    auth.setSignedIn({ csrf_token: "c" });
    await expect(api.me()).rejects.toMatchObject({ status: 401, code: "session_expired" });
    expect(auth.isSessionExpired()).toBe(true);
    const { signInWithKey } = await import("@/lib/api");
    expect(await signInWithKey("ask_fresh_key")).toBe("ok");
    expect(auth.isSessionExpired()).toBe(false);
    expect(auth.getSession().status).toBe("signed_in");
  });
  it("sign-out revokes the session; the next call is a generic 401 and the browser is signed out", async () => {
    const api = await apiAs("ass_revoked_x");
    const { refreshSession, signOut } = await import("@/lib/api");
    const auth = await import("@/lib/auth");
    expect(await refreshSession()).toBeTruthy();
    await signOut();
    expect(auth.getSession().status).toBe("signed_out");
    expect(store.get("agentsearch.mock.cookie")).toBeUndefined(); // the "cookie" is cleared
    await expect(api.me()).rejects.toMatchObject({ status: 401, code: "unauthenticated" });
    expect(auth.isSessionExpired()).toBe(false);
  });
});

describe("workspace validation and SSO start URL", () => {
  it.each(["ab", "Acme", "-acme", "acme-", "has space", "under_score", "a".repeat(41), ""])("rejects %j", (w) => expect(workspaceError(w)).not.toBeNull());
  it.each(["abc", "a-b", "a".repeat(40), "acme-research"])("accepts %j", (w) => expect(workspaceError(w)).toBeNull());
  it("builds the start URL, or the simulated round trip in mock mode", () => {
    expect(ssoStartUrl("http://api:8180", "acme")).toBe("http://api:8180/v1/auth/oidc/start?workspace=acme");
    expect(ssoStartUrl("http://api:8180", "acme", { returnTo: "/search" })).toBe("http://api:8180/v1/auth/oidc/start?workspace=acme&return_to=%2Fsearch");
    expect(ssoStartUrl("x", "acme", { mock: true, nonce: "1" })).toBe("/auth/callback#ok=1&mock_session=ass_mock1&return_to=%2Fchat");
    expect(ssoStartUrl("x", "expired", { mock: true })).toMatch(/^\/auth\/callback#ok=1&mock_session=ass_expired/);
    expect(callbackAction(ssoStartUrl("x", "nosso", { mock: true }).split("#")[1])).toMatchObject({ kind: "error", code: "sso_not_configured" });
  });
});

describe("SSO settings form", () => {
  const f: SsoFormState = { issuer: " https://login.acme.com ", client_id: "web", client_secret: "", groups_claim: "", allowed_domains: "Acme.com, @acme.co.uk,, acme.com", enabled: true };
  it("validates issuer and client id", () => {
    expect(validateSsoForm(f)).toEqual({});
    expect(issuerError("http://idp.acme.com")).toMatch(/https/);
    expect(issuerError("http://localhost:8090/default")).toBeNull();
    expect(issuerError("not a url")).not.toBeNull();
    expect(validateSsoForm({ ...f, client_id: " " }).client_id).toBeDefined();
  });
  it("builds the PUT body: blank secret is omitted, domains parsed, claim defaulted", () => {
    expect(ssoSaveBody(f)).toEqual({ issuer: "https://login.acme.com", client_id: "web", groups_claim: "groups", allowed_domains: ["acme.com", "acme.co.uk"], enabled: true });
    expect(ssoSaveBody({ ...f, client_secret: "s3cret" }).client_secret).toBe("s3cret");
    expect(parseDomains("")).toEqual([]);
  });
});

describe("mock SSO API", () => {
  it("never returns the client secret, only client_secret_set", async () => {
    const api = await apiAs("ask_admin_sso");
    expect((await api.ssoConfig()).configured).toBe(false);
    const saved = await api.saveSso({ issuer: "https://login.acme.com", client_id: "web", client_secret: "top-secret-value", allowed_domains: ["acme.com"] });
    expect(saved).toMatchObject({ configured: true, client_secret_set: true, groups_claim: "groups", enabled: true });
    expect(JSON.stringify(saved)).not.toContain("top-secret-value");
    expect(JSON.stringify(await api.ssoConfig())).not.toContain("top-secret-value");
    // Omitted secret keeps it; "" clears it.
    expect((await api.saveSso({ issuer: "https://login.acme.com", client_id: "web2" })).client_secret_set).toBe(true);
    expect((await api.saveSso({ issuer: "https://login.acme.com", client_id: "web2", client_secret: "" })).client_secret_set).toBe(false);
    await expect(api.saveSso({ issuer: "http://idp.acme.com", client_id: "web" })).rejects.toMatchObject({ status: 400, code: "invalid_issuer" });
  });
  it("tests the connection and removes the config", async () => {
    const api = await apiAs("ask_admin_sso2");
    await expect(api.testSso()).rejects.toMatchObject({ status: 404, code: "sso_not_configured" });
    const good = await api.testSso("https://login.acme.com");
    expect(good.ok).toBe(true);
    expect(good.checks.map((c) => c.name)).toEqual(["discovery", "issuer_match", "jwks", "code_flow"]);
    const bad = await api.testSso("https://bad.example.com");
    expect(bad.ok).toBe(false);
    expect(bad.checks.some((c) => !c.ok)).toBe(true);
    await api.saveSso({ issuer: "https://login.acme.com", client_id: "web" });
    await api.deleteSso();
    expect((await api.ssoConfig()).configured).toBe(false);
  });
  it("members cannot read it", async () => {
    const api = await apiAs("member_sso");
    await expect(api.ssoConfig()).rejects.toMatchObject({ status: 403 });
  });
  it("lists and revokes sessions; /v1/me reports the auth kind", async () => {
    const api = await apiAs("ass_mockSESSION1");
    expect(await api.me()).toMatchObject({ auth: "session" });
    const list = await api.listSessions();
    const cur = list.find((s) => s.current)!;
    expect(cur.prefix).toBe("ass_mockSESS");
    const other = list.find((s) => !s.current)!;
    await api.revokeSession(other.id);
    expect((await api.listSessions()).some((s) => s.id === other.id)).toBe(false);
    expect((await (await apiAs("ask_key")).me()).auth).toBe("key");
  });
  it("audit accepts sign_in rows with actor_label", async () => {
    expect(AUDIT_ACTIONS).toContain("sign_in");
    const api = await apiAs("ask_admin_audit");
    const rows = (await api.audit({ action: "sign_in" })).rows;
    expect(rows.length).toBeGreaterThan(0);
    expect(rows[0].user_label).toBe("Alice");
    expect(normaliseAudit([{ id: "1", at: "x", action: "sign_in", actor_label: "Dee", actor_email: "dee@x" }]).rows[0]).toMatchObject({ user_label: "Dee", user_email: "dee@x" });
  });
});
