// Session cookie + CSRF instead of a bearer token in localStorage; CSP for the web pages.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { buildCsp, originOf, securityHeaders } from "@/lib/csp";

const API = "http://api.test:8180";

type Call = { url: string; init: RequestInit };
type Reply = Response | Error | ((c: Call) => Response | Error);

const store = new Map<string, string>();
const session = new Map<string, string>();
const mapStorage = (m: Map<string, string>) => ({
  getItem: (k: string) => m.get(k) ?? null,
  setItem: (k: string, v: string) => void m.set(k, v),
  removeItem: (k: string) => void m.delete(k),
});

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const apiErr = (status: number, code: string) => json({ error: { code, message: code } }, status);
const SESSION_OK = (csrf: string) => json({ signed_in: true, csrf_token: csrf, expires_at: "2027-01-01T00:00:00Z", via: "key" });

/** Real (non-mock) api module against a scripted fetch. Replies are matched by "METHOD /path" in order. */
async function setup(script: Record<string, Reply[]>) {
  const calls: Call[] = [];
  vi.stubGlobal("window", { localStorage: mapStorage(store), sessionStorage: mapStorage(session) });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const c = { url, init };
      calls.push(c);
      const key = `${(init.method ?? "GET").toUpperCase()} ${new URL(url).pathname}`;
      const queue = script[key];
      if (!queue?.length) throw new Error(`unexpected ${key}`);
      let r = queue.length > 1 ? queue.shift()! : queue[0];
      if (typeof r === "function") r = r(c);
      if (r instanceof Error) throw r;
      return r.clone();
    }),
  );
  vi.stubEnv("NEXT_PUBLIC_MOCK", "0");
  vi.stubEnv("NEXT_PUBLIC_API_URL", API);
  vi.resetModules();
  const mod = await import("@/lib/api");
  const auth = await import("@/lib/auth");
  return { ...mod, auth, calls };
}

const hdr = (c: Call, name: string) => new Headers(c.init.headers).get(name);

beforeEach(() => {
  store.clear();
  session.clear();
});

describe("request(): cookie credentials and CSRF", () => {
  it("sends credentials include, never Authorization, and X-CSRF-Token only on unsafe methods", async () => {
    store.set("agentsearch.apiKey", "ask_should_never_be_sent"); // even with a legacy key lying around
    const { api, calls } = await setup({
      "GET /v1/me": [json({ email: "a@x" })],
      "GET /v1/auth/session": [SESSION_OK("csrf-1")],
      "POST /v1/monitors": [json({ id: "m1" }, 201)],
      "DELETE /v1/monitors/m1": [new Response(null, { status: 204 })],
    });
    await api.me();
    await api.createMonitor("q", null);
    await api.deleteMonitor("m1");
    for (const c of calls) {
      expect(c.init.credentials).toBe("include");
      expect(hdr(c, "Authorization")).toBeNull();
    }
    const by = (k: string) => calls.find((c) => `${c.init.method ?? "GET"} ${new URL(c.url).pathname}` === k)!;
    expect(hdr(by("GET /v1/me"), "X-CSRF-Token")).toBeNull();
    // the token was not known yet: fetched from GET /v1/auth/session before the first unsafe call
    expect(calls.map((c) => new URL(c.url).pathname)).toEqual(["/v1/me", "/v1/auth/session", "/v1/monitors", "/v1/monitors/m1"]);
    expect(hdr(by("POST /v1/monitors"), "X-CSRF-Token")).toBe("csrf-1");
    expect(hdr(by("DELETE /v1/monitors/m1"), "X-CSRF-Token")).toBe("csrf-1");
  });

  it("public (anonymous) calls omit the cookie", async () => {
    const { api, calls } = await setup({ "GET /v1/handoffs/t1": [json({ status: "pending" })] });
    await api.getHandoff("t1");
    expect(calls[0].init.credentials).toBe("omit");
  });

  it("on 403 csrf_failed refetches the token once and retries once", async () => {
    const { api, auth, calls } = await setup({
      "POST /v1/monitors": [apiErr(403, "csrf_failed"), json({ id: "m1" }, 201)],
      "GET /v1/auth/session": [SESSION_OK("csrf-new")],
    });
    auth.setSignedIn({ csrf_token: "csrf-old" });
    expect(await api.createMonitor("q", null)).toMatchObject({ id: "m1" });
    expect(calls.map((c) => `${c.init.method} ${new URL(c.url).pathname} ${hdr(c, "X-CSRF-Token") ?? ""}`.trim())).toEqual([
      "POST /v1/monitors csrf-old",
      "GET /v1/auth/session",
      "POST /v1/monitors csrf-new",
    ]);
    expect(auth.getCsrf()).toBe("csrf-new");
  });

  it("a second csrf_failed is an error (no retry loop); other 403s are not retried", async () => {
    const { api, auth, calls } = await setup({
      "POST /v1/monitors": [apiErr(403, "csrf_failed")],
      "GET /v1/auth/session": [SESSION_OK("csrf-new")],
      "DELETE /v1/monitors/m1": [apiErr(403, "forbidden")],
    });
    auth.setSignedIn({ csrf_token: "csrf-old" });
    await expect(api.createMonitor("q", null)).rejects.toMatchObject({ status: 403, code: "csrf_failed" });
    expect(calls.filter((c) => c.init.method === "POST")).toHaveLength(2);
    calls.length = 0;
    await expect(api.deleteMonitor("m1")).rejects.toMatchObject({ code: "forbidden" });
    expect(calls).toHaveLength(1);
  });

  it("401 session_expired marks the session expired; other 401s sign the browser out", async () => {
    const { api, auth } = await setup({ "GET /v1/me": [apiErr(401, "session_expired"), apiErr(401, "unauthenticated")] });
    auth.setSignedIn({ csrf_token: "c" });
    await expect(api.me()).rejects.toMatchObject({ code: "session_expired" });
    expect(auth.getSession().status).toBe("expired");
    auth.setSignedIn({ csrf_token: "c" });
    await expect(api.me()).rejects.toMatchObject({ code: "unauthenticated" });
    expect(auth.getSession().status).toBe("signed_out");
  });

  it("sign-in with a key posts it once and keeps nothing in storage", async () => {
    const { signInWithKey, auth, calls } = await setup({ "POST /v1/auth/session": [SESSION_OK("csrf-k"), apiErr(401, "unauthenticated")] });
    expect(await signInWithKey("ask_valid_key")).toBe("ok");
    expect(JSON.parse(String(calls[0].init.body))).toEqual({ api_key: "ask_valid_key" });
    expect(calls[0].init.credentials).toBe("include");
    expect(auth.getSession()).toMatchObject({ status: "signed_in", csrf: "csrf-k", via: "key" });
    expect(store.size + session.size).toBe(0);
    expect(await signInWithKey("ask_bad")).toBe("invalid");
  });
});

describe("legacy localStorage key migration", () => {
  it("exchanges the stored key for a session, then removes it", async () => {
    store.set("agentsearch.apiKey", "ask_owner_key");
    session.set("agentsearch.sessionExpired", "1");
    const { auth, calls } = await setup({ "POST /v1/auth/session": [SESSION_OK("csrf-m")] });
    const { bootSession } = await import("@/lib/session");
    await bootSession();
    expect(JSON.parse(String(calls[0].init.body))).toEqual({ api_key: "ask_owner_key" });
    expect(store.has("agentsearch.apiKey")).toBe(false);
    expect(session.has("agentsearch.sessionExpired")).toBe(false);
    expect(auth.getSession().status).toBe("signed_in");
    expect(calls).toHaveLength(1); // signed in by the exchange: no extra session check
  });

  it("401: removes the key and shows the normal sign-in", async () => {
    store.set("agentsearch.apiKey", "ask_revoked");
    const { auth } = await setup({ "POST /v1/auth/session": [apiErr(401, "unauthenticated")], "GET /v1/auth/session": [apiErr(401, "unauthenticated")] });
    const { bootSession } = await import("@/lib/session");
    await bootSession();
    expect(store.has("agentsearch.apiKey")).toBe(false);
    expect(auth.getSession().status).toBe("signed_out");
  });

  it("network error: keeps the key for the next load", async () => {
    store.set("agentsearch.apiKey", "ask_owner_key");
    await setup({ "POST /v1/auth/session": [new TypeError("offline")] });
    const { migrateLegacyKey } = await import("@/lib/legacyKey");
    expect(await migrateLegacyKey()).toBe("kept");
    expect(store.get("agentsearch.apiKey")).toBe("ask_owner_key");
  });

  it("nothing stored: no request", async () => {
    const { calls } = await setup({});
    const { migrateLegacyKey } = await import("@/lib/legacyKey");
    expect(await migrateLegacyKey()).toBe("none");
    expect(calls).toHaveLength(0);
  });
});

describe("CSP builder", () => {
  const directive = (csp: string, name: string) => csp.split("; ").find((d) => d.startsWith(`${name} `)) ?? "";

  it("production: nonce + strict-dynamic, no unsafe-inline/unsafe-eval for scripts", () => {
    const csp = buildCsp({ nonce: "abc123==", apiOrigin: "http://localhost:8180/", dev: false });
    const script = directive(csp, "script-src");
    expect(script).toBe("script-src 'self' 'nonce-abc123==' 'strict-dynamic'");
    expect(script).not.toMatch(/unsafe-inline|unsafe-eval/);
    expect(directive(csp, "style-src")).toBe("style-src 'self' 'nonce-abc123=='");
    expect(directive(csp, "frame-ancestors")).toBe("frame-ancestors 'none'");
    expect(directive(csp, "connect-src")).toBe("connect-src 'self' http://localhost:8180");
    expect(directive(csp, "form-action")).toBe("form-action 'self' http://localhost:8180");
    expect(directive(csp, "object-src")).toBe("object-src 'none'");
    expect(directive(csp, "base-uri")).toBe("base-uri 'self'");
    expect(directive(csp, "default-src")).toBe("default-src 'self'");
    expect(directive(csp, "img-src")).toBe("img-src 'self' data: blob:");
  });

  it("same-origin API (production image): connect-src is just 'self'", () => {
    expect(directive(buildCsp({ nonce: "n", apiOrigin: "" }), "connect-src")).toBe("connect-src 'self'");
    expect(directive(buildCsp({ nonce: "n", apiOrigin: undefined }), "connect-src")).toBe("connect-src 'self'");
  });

  it("development only adds unsafe-eval (React dev tooling)", () => {
    const script = directive(buildCsp({ nonce: "n", dev: true }), "script-src");
    expect(script).toContain("'unsafe-eval'");
    expect(script).not.toContain("'unsafe-inline'");
  });

  it("origins and static headers", () => {
    expect(originOf("https://search.example.com/api/x")).toBe("https://search.example.com");
    expect(originOf("javascript:alert(1)")).toBeNull();
    expect(originOf("/relative")).toBeNull();
    expect(securityHeaders({ https: false })).not.toHaveProperty("Strict-Transport-Security");
    expect(securityHeaders({ https: true })).toMatchObject({
      "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
      "X-Frame-Options": "DENY",
      "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "strict-origin-when-cross-origin",
      "Cross-Origin-Opener-Policy": "same-origin",
    });
  });
});
