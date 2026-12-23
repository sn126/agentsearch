// Serving under a path prefix (AS_WEB_BASE_PATH).
import { afterEach, describe, expect, it, vi } from "vitest";
import { normaliseBasePath, resolveApiUrl, stripBase, withBase } from "@/lib/basePath";
import { securityHeaders } from "@/lib/csp";
import { safeReturnTo } from "@/lib/sso";

const B = "/agentsearch";

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.resetModules();
});

describe("base path helpers", () => {
  it("normalises the build-time value and refuses anything but a plain path", () => {
    for (const v of [undefined, null, "", "/", " "]) expect(normaliseBasePath(v)).toBe("");
    for (const v of ["/agentsearch", "agentsearch", "/agentsearch/"]) expect(normaliseBasePath(v)).toBe(B);
    expect(normaliseBasePath("/a/b-1")).toBe("/a/b-1");
    for (const v of ["https://sn126.com/agentsearch", "/a b", "/a//b", "/..", "/a?x"]) expect(() => normaliseBasePath(v)).toThrow();
  });

  it("puts a relative API under the prefix and leaves an absolute one alone", () => {
    expect(resolveApiUrl("", "")).toBe("");
    expect(resolveApiUrl("", B)).toBe(B);
    expect(resolveApiUrl("https://sn126.com/agentsearch/", B)).toBe("https://sn126.com/agentsearch");
    expect(resolveApiUrl(undefined, B)).toBe("http://localhost:8180");
  });

  it("prefixes root-relative links only", () => {
    expect(withBase("/docs", B)).toBe("/agentsearch/docs");
    expect(withBase("/docs", "")).toBe("/docs");
    for (const v of ["#features", "//host/x", "https://github.com/x"]) expect(withBase(v, B)).toBe(v);
  });

  it("strips the prefix at a segment boundary", () => {
    expect(stripBase("/agentsearch/chat", B)).toBe("/chat");
    expect(stripBase("/agentsearch", B)).toBe("/");
    expect(stripBase("/agentsearch?x=1", B)).toBe("/?x=1");
    expect(stripBase("/agentsearchx", B)).toBe("/agentsearchx");
    expect(stripBase("/chat", "")).toBe("/chat");
  });
});

describe("return_to under a prefix", () => {
  it("returns app paths and stays inside the app", () => {
    expect(safeReturnTo("/research?x=../1", B)).toBe("/research?x=../1");
    expect(safeReturnTo("/agentsearch/chat", B)).toBe("/chat");
    for (const v of ["/agentsearch//evil.test", "//evil.test", "/../other", "/a/%2e%2E/..", "/agentsearch/.%2e/other", "https://evil.test"])
      expect(safeReturnTo(v, B)).toBe("/chat");
  });

  it("is unchanged at the root", () => {
    expect(safeReturnTo("/agentsearch/chat", "")).toBe("/agentsearch/chat");
  });
});

describe("requests from a prefixed build", () => {
  it("sends API calls, event streams and sign-in redirects under the prefix", async () => {
    vi.stubEnv("NEXT_PUBLIC_BASE_PATH", B);
    vi.stubEnv("NEXT_PUBLIC_API_URL", "");
    const urls: string[] = [];
    vi.stubGlobal("fetch", async (url: string) => {
      urls.push(url);
      return new Response("{}", { status: 200 });
    });
    vi.resetModules();
    const { api, API_URL, refreshSession } = await import("@/lib/api");
    const { googleStartUrl, ssoStartUrl } = await import("@/lib/sso");
    await refreshSession();
    await api.me();
    expect(urls).toEqual(["/agentsearch/v1/auth/session", "/agentsearch/v1/me"]);
    const stop = new AbortController();
    void Promise.resolve(api.followRun("r1", () => undefined, stop.signal)).catch(() => undefined);
    await vi.waitFor(() => expect(urls).toContain("/agentsearch/v1/runs/r1/events"));
    stop.abort();
    expect(googleStartUrl(API_URL)).toBe("/agentsearch/v1/auth/google/start");
    expect(ssoStartUrl(API_URL, "acme")).toBe("/agentsearch/v1/auth/oidc/start?workspace=acme");
    expect(googleStartUrl(API_URL, { mock: true })).toMatch(/^\/agentsearch\/auth\/callback#/);
  });

  it("does not let HSTS speak for the shared host's subdomains", () => {
    expect(securityHeaders({ https: true, sharedHost: true })["Strict-Transport-Security"]).toBe("max-age=63072000");
  });
});
