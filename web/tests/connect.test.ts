import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { AddConnector } from "@/components/connectors/AddConnector";
import { ConnectorRow } from "@/components/connectors/ConnectorRow";
import { DiagnosticsList, StepList } from "@/components/connectors/connect-ui";
import { HandoffCard } from "@/components/connectors/HandoffView";
import { MethodForm } from "@/components/connectors/MethodForm";
import {
  buildConfig,
  checklistState,
  checklistSummary,
  connectErrorText,
  connectorMethod,
  handoffValues,
  makeLookup,
  orderedMethods,
  parseFieldText,
  resolveTemplate,
  safeUrl,
  stepView,
  UNRESOLVED_NOTE,
} from "@/lib/connect";
import { MOCK_MANIFESTS } from "@/lib/mock";
import type { Connector, ConnectorManifest, Diagnostic, HandoffPublic, ManifestField } from "@/lib/types";

const gdrive = MOCK_MANIFESTS.find((m) => m.kind === "gdrive")!;
const creds = gdrive.methods.find((m) => m.id === "credentials")!;
const keyField = creds.fields!.find((f) => f.type === "file")!;
const KEY = {
  type: "service_account",
  project_id: "acme-search-4821",
  private_key: "-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----\n",
  client_email: "of@acme-search-4821.iam.gserviceaccount.com",
  client_id: "104857392016482039571",
};
const wrap = (el: ReturnType<typeof createElement>) =>
  renderToStaticMarkup(createElement(QueryClientProvider, { client: new QueryClient() }, el));

describe("placeholder resolution", () => {
  const lookup = makeLookup({ service_account_json: KEY, impersonate: "a@b.co" }, ["s1", "s2"]);
  it("resolves field paths and @scopes", () => {
    expect(resolveTemplate("{service_account_json.project_id}", lookup)).toBe("acme-search-4821");
    expect(resolveTemplate("scopes {@scopes}", lookup)).toBe("scopes s1,s2");
  });
  it("encodes values inside URLs", () => {
    const l = makeLookup({ k: { project_id: "a b&c" } });
    expect(resolveTemplate("https://x.test/?project={k.project_id}", l, { url: true })).toBe("https://x.test/?project=a%20b%26c");
  });
  it("returns null when a value is missing; the step keeps its text only", () => {
    const empty = makeLookup({});
    expect(resolveTemplate("{service_account_json.client_id}", empty)).toBeNull();
    const step = creds.next_steps![0];
    const v = stepView(step, empty);
    expect(v.unresolved).toBe(true);
    expect(v.url).toBeUndefined();
    expect(v.text).not.toContain("{");
    const html = renderToStaticMarkup(createElement(StepList, { steps: creds.next_steps!, lookup: empty, label: "Next" }));
    expect(html).toContain(UNRESOLVED_NOTE);
    expect(html).not.toContain("project=");
    expect(html).toContain("Turn on the Drive API for your project.");
  });
  it("resolved steps link to the user's own project in a new tab, with copy buttons", () => {
    const html = renderToStaticMarkup(createElement(StepList, { steps: creds.next_steps!, lookup, label: "Next" }));
    expect(html).toContain("drive.googleapis.com?project=acme-search-4821");
    expect(html).toContain('target="_blank"');
    expect(html).toContain('rel="noopener noreferrer"');
    expect(html).toContain("104857392016482039571");
    expect(html).toContain('aria-label="Copy Client ID"');
    expect(html).not.toContain(UNRESOLVED_NOTE);
  });
  it("handoff values resolve flat keys and never include the key itself", () => {
    const v = handoffValues(creds, lookup);
    expect(v).toEqual({ "service_account_json.client_id": KEY.client_id, "@scopes": "s1,s2" });
    expect(JSON.stringify(v)).not.toContain("PRIVATE KEY");
    // The public page resolves the same steps from those flat values.
    expect(resolveTemplate("{service_account_json.client_id}", makeLookup(v))).toBe(KEY.client_id);
  });
  it("only https (or local dev) links are rendered", () => {
    expect(safeUrl("javascript:alert(1)")).toBeUndefined();
    expect(safeUrl("http://evil.test/")).toBeUndefined();
    expect(safeUrl("https://admin.google.com/x")).toBe("https://admin.google.com/x");
  });
});

describe("file parsing and expect errors", () => {
  it("accepts a service account key and summarises it without the private key", () => {
    const r = parseFieldText(JSON.stringify(KEY), keyField);
    expect(r.ok).toBe(true);
    if (r.ok) {
      expect(r.summary).toContain("acme-search-4821");
      expect(r.summary).not.toContain("PRIVATE");
    }
  });
  it.each([
    ["", "empty"],
    ["not json", "not a JSON file"],
    ["[1,2]", "does not hold a key"],
    [JSON.stringify({ web: { client_id: "x" } }), "OAuth client file"],
    [JSON.stringify({ type: "authorized_user" }), '"authorized user" file'],
    [JSON.stringify({ project_id: "p" }), "not a service account key"],
    [JSON.stringify({ type: "service_account", project_id: "p", client_email: "a@b" }), "missing private_key, client_id"],
  ])("%s -> %s", (text, msg) => {
    const r = parseFieldText(text, keyField);
    expect(r.ok).toBe(false);
    if (!r.ok) expect(r.error).toContain(msg);
  });
  it("buildConfig drops empty optional fields and keeps the parsed key", () => {
    const fields = creds.fields as ManifestField[];
    expect(buildConfig(fields, { service_account_json: KEY, impersonate: " a@b.co ", drive_id: "" })).toEqual({
      service_account_json: KEY,
      impersonate: "a@b.co",
    });
  });
});

describe("manifest rendering", () => {
  it("orders recommended methods first", () => {
    const m: ConnectorManifest = { ...gdrive, methods: [creds, { ...gdrive.methods[0] }] };
    expect(orderedMethods(m).map((x) => x.id)).toEqual(["oauth", "credentials"]);
  });
  it("starting at the method step shows both ways, with the unavailable one disabled and linked to the runbook", () => {
    const off: ConnectorManifest = {
      ...gdrive,
      methods: gdrive.methods.map((m) => (m.id === "oauth" ? { ...m, available: false, unavailable_reason: "operator_not_configured" } : m)),
    };
    const html = wrap(createElement(AddConnector, { manifests: [off], start: { kind: "gdrive" }, onDone: () => {}, onCancel: () => {} }));
    expect(html).toContain("How do you want to connect Google Drive?");
    expect(html).toContain("Your operator has not set up Google sign-in yet.");
    expect(html).toContain("google-setup.md");
    expect(html).toContain('aria-disabled="true"');
    expect(html).toContain("Recommended");
  });
  it("renders the credentials fields from the manifest with Where do I get this?", () => {
    const html = wrap(createElement(MethodForm, { manifest: gdrive, method: creds, onDone: () => {}, onCancel: () => {} }));
    expect(html).toContain("Service account key file");
    expect(html).toContain("Choose file");
    expect(html).toContain("Paste instead");
    expect(html).toContain('accept=".json,application/json"');
    expect(html).toContain("Where do I get this?");
    expect(html).toContain("console.cloud.google.com/projectcreate");
    expect(html).toContain("Act as user");
    expect(html).toContain("Test connection");
    // Create stays disabled until the checks pass; no next steps before the key is added.
    expect(html).toMatch(/<button type="submit"[^>]*disabled/);
    expect(html).not.toContain("Next steps");
  });
  it("a needs_reauth sign-in connector offers Reconnect; a key connector offers Update key", () => {
    const base: Connector = { id: "c", kind: "gdrive", name: "Sales", config: { oauth: "***" }, schedule_cron: "", status: "needs_reauth", created_at: "2026-12-01T00:00:00Z" };
    expect(connectorMethod(base)).toBe("oauth");
    const html = wrap(createElement(ConnectorRow, { c: base, admin: true, manifest: gdrive }));
    expect(html).toContain(">Reconnect<");
    expect(html).toContain("needs reconnecting");
    expect(html).toContain(">Diagnose<");
    const key = wrap(createElement(ConnectorRow, { c: { ...base, config: { service_account_json: "***" } }, admin: true, manifest: gdrive }));
    expect(key).toContain(">Update key<");
    expect(key).not.toContain(">Reconnect<");
    const member = wrap(createElement(ConnectorRow, { c: base, admin: false, manifest: gdrive }));
    expect(member).not.toContain(">Reconnect<");
    expect(member).toContain("Ask a workspace admin");
  });
});

describe("diagnostics states", () => {
  const d = (status: Diagnostic["status"], id: string = status): Diagnostic => ({ id, label: `Check ${id}`, status, message: `m-${id}` });
  it("summarises the overall state", () => {
    expect(checklistState([])).toBe("idle");
    expect(checklistState([d("ok"), d("skipped")])).toBe("ok");
    expect(checklistState([d("ok"), d("pending"), d("skipped", "s")])).toBe("pending");
    expect(checklistState([d("ok"), d("fail"), d("pending")])).toBe("fail");
    expect(checklistSummary([d("ok")])).toContain("All checks passed");
    expect(checklistSummary([d("pending")])).toContain("Test again in a few minutes");
    expect(checklistSummary([d("fail")])).toContain("Check failed: “Check fail”");
  });
  it("renders each status with words, a live status line and fix links in a new tab", () => {
    const list: Diagnostic[] = [d("ok"), { ...d("pending"), fix: { label: "Open domain-wide delegation", url: "https://admin.google.com/ac/owl/domainwidedelegation" } }, d("skipped", "x")];
    const html = renderToStaticMarkup(createElement(DiagnosticsList, { diagnostics: list }));
    expect(html).toContain('role="status"');
    expect(html).toContain("Waiting for Google");
    expect(html).toContain("Passed");
    expect(html).toContain("Skipped");
    expect(html).toContain('data-status="pending"');
    expect(html).toMatch(/href="https:\/\/admin\.google\.com[^"]*" target="_blank"/);
    expect(renderToStaticMarkup(createElement(DiagnosticsList, { diagnostics: list, stale: true }))).toContain("Test again");
  });
  it("explains OAuth return errors in plain words", () => {
    expect(connectErrorText("access_denied")).toContain("cancelled");
    expect(connectErrorText("weird")).toContain("weird");
  });
});

describe("handoff page", () => {
  const h: HandoffPublic = {
    tenant_display: "Acme",
    requester_email: "dana@acme.test",
    kind_title: "Google Drive",
    method_label: "Service account key",
    steps: creds.handoff!.steps,
    values: { "service_account_json.client_id": KEY.client_id, "@scopes": "https://www.googleapis.com/auth/drive.readonly" },
    note: "Thanks!",
    status: "open",
    created_at: "2026-12-15T10:00:00Z",
  };
  it("open: who asked, numbered steps with copy buttons, and I've done this", () => {
    const html = renderToStaticMarkup(createElement(HandoffCard, { h }));
    expect(html).toContain("dana@acme.test needs your help to connect Google Drive");
    expect(html).toContain("Thanks!");
    expect(html).toContain(KEY.client_id);
    expect(html).toContain("auth/drive.readonly");
    expect(html).toContain('aria-label="Copy Client ID"');
    expect(html).toContain("I&#x27;ve done this");
    expect(html).not.toContain(UNRESOLVED_NOTE);
  });
  it("done and expired states", () => {
    const done = renderToStaticMarkup(createElement(HandoffCard, { h: { ...h, status: "done" } }));
    expect(done).toContain("Marked done");
    expect(done).not.toContain("I&#x27;ve done this");
    const exp = renderToStaticMarkup(createElement(HandoffCard, { h: { ...h, status: "expired" } }));
    expect(exp).toContain("This link has expired");
    expect(exp).not.toContain(KEY.client_id);
  });
});

describe("mock endpoints (NEXT_PUBLIC_MOCK=1)", () => {
  let api: typeof import("@/lib/api").api;
  const store = new Map<string, string>();
  beforeAll(async () => {
    vi.stubGlobal("window", {
      localStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => store.set(k, v), removeItem: (k: string) => store.delete(k) },
    });
    store.set("agentsearch.mock.cookie", "ask_admin");
    vi.stubEnv("NEXT_PUBLIC_MOCK", "1");
    vi.resetModules();
    api = (await import("@/lib/api")).api;
  });
  it("kinds, dry-run diagnose (pending until the admin is done), handoff round trip, create", async () => {
    const kinds = await api.connectorKinds();
    expect(kinds.map((k) => k.kind)).toEqual(["gdrive", "files"]);
    expect(kinds[0].methods[0].available).toBe(true);

    const config = { service_account_json: KEY, impersonate: "admin@acme.test" };
    const first = await api.diagnoseDraft({ kind: "gdrive", method: "credentials", config });
    expect(first.ok).toBe(false);
    expect(first.diagnostics.map((x) => x.status)).toEqual(["ok", "pending", "skipped", "skipped"]);
    const e = await api.createConnector({ kind: "gdrive", name: "x", config }).catch((x) => x);
    expect(e.code).toBe("invalid_config");
    expect(Array.isArray(e.details.diagnostics)).toBe(true);

    const bad = await api.createHandoff({ kind: "gdrive", method: "credentials", values: { service_account_json: "secret" } }).catch((x) => x);
    expect(bad.status).toBe(422);
    const ho = await api.createHandoff({ kind: "gdrive", method: "credentials", values: { "service_account_json.client_id": KEY.client_id } });
    const token = ho.url.split("/handoff/")[1];
    expect(token).toMatch(/^hof_/);
    store.delete("agentsearch.mock.cookie"); // the public page works signed out
    const pub = await api.getHandoff(token);
    expect(pub.status).toBe("open");
    expect(JSON.stringify(pub)).not.toContain("PRIVATE KEY");
    expect((await api.completeHandoff(token, "done")).status).toBe("done");
    store.set("agentsearch.mock.cookie", "ask_admin");
    expect((await api.listHandoffs())[0].status).toBe("done");

    const second = await api.diagnoseDraft({ kind: "gdrive", method: "credentials", config });
    expect(second.ok).toBe(true);
    const c = await api.createConnector({ kind: "gdrive", name: "Company drive", config });
    expect(c.config.service_account_json).toBe("***");
  });
  it("reconnect clears needs_reauth; per-connector diagnose says to reconnect", async () => {
    const list = await api.listConnectors();
    const sales = list.connectors.find((c) => c.status === "needs_reauth")!;
    const d = await api.diagnoseConnector(sales.id);
    expect(d.diagnostics[0]).toMatchObject({ status: "fail", message: expect.stringContaining("reconnect") });
    const { authorize_url } = await api.oauthStart({ kind: "gdrive", name: sales.name, connector_id: sales.id });
    expect(authorize_url).toContain(`connected=${sales.id}`);
    expect((await api.listConnectors()).connectors.find((c) => c.id === sales.id)!.status).toBe("active");
  });
});
