import { createElement as h, type ComponentType, type ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { AdminNav, SectionDenied } from "@/components/admin/AdminShell";
import { AclList, ExplainResult, PathChain, ProbesView, VerdictBanner } from "@/components/admin/AccessScreen";
import { SourceLink } from "@/components/admin/bits";
import { CoverageView } from "@/components/admin/CoverageScreen";
import { RequestTable, VerifyOutcome } from "@/components/admin/ErasureScreen";
import { ModelsView, RouteCell } from "@/components/admin/ModelsScreen";
import { OverRow } from "@/components/admin/OversharingScreen";
import { Directory, Unresolved } from "@/components/admin/PermissionsScreen";
import { SetupView } from "@/components/admin/SetupScreen";
import { VerifyResult } from "@/components/admin/AuditScreen";
import {
  accessHref,
  auditExportPath,
  auditFormFilters,
  can,
  canSee,
  daysText,
  deniedText,
  detailsText,
  doctorErrorText,
  firstSection,
  internalHref,
  localToIso,
  nextStep,
  PERMISSIONS,
  qs,
  reasonHelp,
  reasonLabel,
  roleOf,
  sectionForPath,
  sectionsFor,
  showAdminNav,
  slaStatus,
  sourceHref,
} from "@/lib/admin";
import type { AccessExplain, CoverageReport, ErasureRequest, ModelsReport, OversharedItem, SetupReport } from "@/lib/admin-types";
import type { Me, Role } from "@/lib/types";

const wrap = (el: ReactElement) => renderToStaticMarkup(h(QueryClientProvider, { client: new QueryClient() }, el));
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const r = <P>(C: ComponentType<P>, p: P) => wrap(h(C as ComponentType<any>, p as any));
const me = (o: Partial<Me>): Me => ({ tenant_id: "t", user_id: "u", email: "a@acme.test", principals: [], role: "member", kind: "human", ...o });
const H = 3600_000;

// ---------- role table ----------

describe("role → permission table mirrors the contract", () => {
  const table: Record<string, Role[]> = {
    "models.read": ["admin", "security_admin"],
    "models.manage": ["admin"],
    "access.review": ["admin", "security_admin"],
    "coverage.read": ["admin", "security_admin"],
    "tenant.manage": ["admin"],
    "audit.read": ["admin", "security_admin", "auditor"],
    "erasure.read": ["admin", "security_admin", "auditor"],
    "erasure.manage": ["admin"],
    "users.manage": ["admin"],
    "scim.manage": ["admin", "security_admin"],
    "directory.read": ["admin", "security_admin"],
  };
  it("has exactly the contract's permissions and holders", () => {
    expect(Object.keys(PERMISSIONS).sort()).toEqual(Object.keys(table).sort());
    for (const [perm, roles] of Object.entries(table)) expect([...PERMISSIONS[perm as keyof typeof PERMISSIONS]].sort()).toEqual([...roles].sort());
  });
  it("members hold none of them", () => {
    for (const p of Object.keys(table)) expect(can("member", p as keyof typeof PERMISSIONS)).toBe(false);
  });
  it("sections per role", () => {
    expect(sectionsFor("admin").map((s) => s.id)).toEqual(["setup", "models", "permissions", "coverage", "access", "oversharing", "audit", "erasure", "members"]);
    expect(sectionsFor("security_admin").map((s) => s.id)).toEqual(["models", "permissions", "coverage", "access", "oversharing", "audit", "erasure", "members"]);
    expect(sectionsFor("auditor").map((s) => s.id)).toEqual(["audit", "erasure"]);
    expect(sectionsFor("member")).toEqual([]);
  });
  it("non-admins land on their first section; members have none", () => {
    expect(firstSection("admin")?.href).toBe("/admin");
    expect(firstSection("security_admin")?.href).toBe("/admin/models");
    expect(firstSection("auditor")?.href).toBe("/admin/audit");
    expect(firstSection("member")).toBeNull();
    expect(canSee("auditor", "models")).toBe(false);
    expect(canSee("security_admin", "members")).toBe(true); // SCIM tokens only
    expect(canSee("security_admin", "setup")).toBe(false);
  });
  it("Admin nav shows for admin, security admin and auditor humans only", () => {
    expect(showAdminNav(me({ role: "admin" }))).toBe(true);
    expect(showAdminNav(me({ role: "security_admin" }))).toBe(true);
    expect(showAdminNav(me({ role: "auditor" }))).toBe(true);
    expect(showAdminNav(me({ role: "member" }))).toBe(false);
    expect(showAdminNav(me({ role: undefined }))).toBe(false);
    expect(showAdminNav(me({ role: "admin", kind: "service" }))).toBe(false);
    expect(showAdminNav(undefined)).toBe(false);
    expect(roleOf(me({ role: undefined }))).toBe("member");
  });
  it("maps paths to sections", () => {
    expect(sectionForPath("/admin")?.id).toBe("setup");
    expect(sectionForPath("/admin/")?.id).toBe("setup");
    expect(sectionForPath("/admin/access")?.id).toBe("access");
    expect(sectionForPath("/admin/audit/x")?.id).toBe("audit");
    expect(sectionForPath("/settings")).toBeNull();
  });
  it("a denied visit names the role and who may see it", () => {
    expect(deniedText("auditor", "models")).toBe("Your role (auditor) cannot see Models. It is available to: admin or security admin.");
    const html = r(SectionDenied, { role: "auditor", id: "models" });
    expect(html).toContain("Your role (auditor) cannot see Models");
    expect(html).toContain('href="/admin/audit"');
    expect(r(SectionDenied, { role: "member", id: "audit" })).toContain("has no admin sections");
  });
  it("the sub-navigation lists only the role's sections and marks the current one", () => {
    const html = r(AdminNav, { sections: sectionsFor("auditor"), current: "audit", role: "auditor" });
    expect(html).toContain('href="/admin/audit"');
    expect(html).toContain('href="/admin/erasure"');
    expect(html).not.toContain('href="/admin/models"');
    expect(html).toMatch(/aria-current="page"[^>]*>Audit log/);
  });
});

// ---------- pure helpers ----------

describe("helpers", () => {
  const now = Date.parse("2026-12-17T12:00:00Z");
  const req = (o: Partial<ErasureRequest>) => ({ state: "running", due_at: null, completed_at: null, overdue: false, receipt: null, ...o }) as ErasureRequest;
  it("SLA countdown, overdue and completion text", () => {
    expect(slaStatus(req({ due_at: new Date(now + 5 * H).toISOString() }), now)).toMatchObject({ text: "Due in 5 h", overdue: false });
    expect(slaStatus(req({ due_at: new Date(now + 2 * H).toISOString() }), now).tone).toBe("warn");
    expect(slaStatus(req({ due_at: new Date(now + 30 * 60_000).toISOString() }), now).text).toBe("Due in 30 min");
    expect(slaStatus(req({ due_at: new Date(now - 6 * H).toISOString() }), now)).toMatchObject({ text: "Overdue by 6 h", tone: "bad", overdue: true });
    expect(slaStatus(req({ due_at: new Date(now - 60 * H).toISOString() }), now).text).toBe("Overdue by 2 d 12 h");
    expect(slaStatus(req({ overdue: true, due_at: new Date(now + H).toISOString() }), now).overdue).toBe(true);
    expect(slaStatus(req({ state: "completed", receipt: { within_sla: true } as ErasureRequest["receipt"] }), now).text).toBe("Completed within the deadline");
    expect(slaStatus(req({ state: "completed", due_at: new Date(now).toISOString(), completed_at: new Date(now + H).toISOString() }), now).tone).toBe("warn");
    expect(slaStatus(req({ state: "cancelled" }), now).text).toBe("Cancelled");
  });
  it("overshare reason labels and plain-language help use the thresholds", () => {
    expect(reasonLabel("public")).toBe("Public");
    expect(reasonLabel("large_group")).toBe("Large group");
    expect(reasonLabel("new_kind")).toBe("new kind");
    expect(reasonHelp("broad_reach", { ratio: 0.5, large_group: 25 })).toContain("More than 50%");
    expect(reasonHelp("large_group", { ratio: 0.5, large_group: 25 })).toContain("25 or more");
    expect(reasonHelp("link")).toMatch(/sharing link/);
  });
  it("source links only for absolute http(s)", () => {
    expect(sourceHref("https://drive.google.com/file/d/1/view")).toBe("https://drive.google.com/file/d/1/view");
    expect(sourceHref("http://intranet.acme.test/a b")).toBeNull();
    for (const bad of ["javascript:alert(1)", "JaVaScRiPt:alert(1)", "file:///srv/x.pdf", "mailto:a@b.c", "//evil.com/x", "/relative", "https://", "data:text/html,x", null, 42, "java\tscript:alert(1)"])
      expect(sourceHref(bad)).toBeNull();
  });
  it("internal setup links stay inside the app", () => {
    expect(internalHref("/admin/models")).toBe("/admin/models");
    for (const bad of ["https://evil.com", "//evil.com", "/\\evil.com", "javascript:x", null]) expect(internalHref(bad)).toBeNull();
  });
  it("audit filters, export path and details", () => {
    const f = auditFormFilters({ actor: " ann ", action: "role_changed", since: "2026-12-01T09:30", until: "" });
    expect(f).toMatchObject({ actor: "ann", action: "role_changed", until: undefined });
    expect(f.since).toBe(new Date("2026-12-01T09:30").toISOString());
    expect(auditExportPath("csv", f)).toBe(`/v1/tenant/audit.csv?actor=ann&action=role_changed&since=${encodeURIComponent(f.since!)}&limit=100000`);
    expect(auditExportPath("json", {}, 5)).toBe("/v1/tenant/audit.json?limit=5");
    expect(auditExportPath("json", {}, 10 ** 7)).toBe("/v1/tenant/audit.json?limit=100000");
    expect(localToIso("")).toBeUndefined();
    expect(localToIso("garbage")).toBeUndefined();
    expect(detailsText({ from: "member", to: "auditor", n: null })).toBe("from=member · to=auditor · n=none");
    expect(detailsText({ long: "x".repeat(300) }, 20)).toHaveLength(20);
    expect(detailsText(null)).toBe("");
  });
  it("query strings, deep links, retention text, doctor errors", () => {
    expect(qs({ a: "1", b: undefined, c: "", d: 0, e: false })).toBe("?a=1&d=0&e=false");
    expect(qs({})).toBe("");
    expect(accessHref("user:ann@acme.test", "gdrive:1")).toBe("/admin/access?user=ann%40acme.test&doc=gdrive%3A1");
    expect(accessHref(null, "d")).toBe("/admin/access?doc=d");
    expect(daysText(null)).toBe("keep forever");
    expect(daysText(90)).toBe("90 days");
    expect(daysText(1)).toBe("1 day");
    expect(daysText(0.04)).toBe("1 hour");
    expect(doctorErrorText({ status: 409, code: "doctor_running" })).toMatch(/one runs at a time/);
    expect(doctorErrorText({ status: 409, code: "doctor_disabled" })).toMatch(/turned off/);
    expect(doctorErrorText({ status: 502, code: "doctor_failed", message: "connection refused" })).toBe("Could not reach the model's endpoint: connection refused");
  });
  it("next setup step prefers required todo steps", () => {
    expect(nextStep([{ status: "done" }, { status: "todo", optional: true, id: "a" }, { status: "todo", id: "b" }] as never)).toMatchObject({ id: "b" });
    expect(nextStep([{ status: "done" }] as never)).toBeNull();
  });
});

// ---------- screens ----------

const setup: SetupReport = {
  done: 2,
  total: 4,
  steps: [
    { id: "idp", title: "Connect your identity provider", status: "done", detail: "SSO is on.", href: "/settings" },
    { id: "permissions", title: "Check permissions", status: "warn", detail: "4 unresolved.", href: "/admin/permissions" },
    { id: "probes", title: "Add access probes", status: "todo", detail: "Add one.", href: "/admin/access" },
    { id: "evil", title: "Bad link", status: "todo", detail: null, href: "https://evil.com", optional: true },
  ],
};

describe("setup checklist", () => {
  it("shows progress, states, the next step and safe links", () => {
    const html = r(SetupView, { report: setup });
    expect(html).toContain('role="progressbar"');
    expect(html).toContain('aria-valuenow="2"');
    expect(html).toContain('aria-valuemax="4"');
    expect(html).toContain("2 of 4 steps done");
    expect(html).toContain('data-status="done"');
    expect(html).toContain('data-status="warn"');
    expect(html).toContain("Needs a look");
    expect(html).toContain('href="#step-probes"');
    expect(html).toContain('href="/admin/access"');
    expect(html).not.toContain("evil.com");
  });
  it("empty state explains itself", () => {
    expect(r(SetupView, { report: { steps: [], done: 0, total: 0 } })).toContain("No setup steps came back");
  });
});

const models: ModelsReport = {
  preset: "t1",
  local_models_only: true,
  pinned: null,
  problems: ["stage plan at tier lite -> qwen: model tier T3 is below T2 for this stage"],
  stages: ["plan", "answer"],
  tiers: ["lite", "pro"],
  routes: [
    { stage: "plan", tier: "lite", model: "qwen", model_tier: "T3", min_tier: "T2", local: true, ok: false },
    { stage: "plan", tier: "pro", model: "opus", model_tier: "T1", min_tier: "T2", local: false, ok: true },
    { stage: "answer", tier: "pro", model: "opus", model_tier: "T1", min_tier: "T2", local: false, ok: true },
  ],
  models: [
    {
      name: "qwen",
      endpoint: "vllm",
      local: true,
      declared_tier: "T2",
      effective_tier: "T3",
      used_by: ["plan/lite"],
      below_declared: true,
      doctor: { tier: "T3", at: "2026-12-16T10:00:00Z", probes: { text: true, parallel_tools: false }, reasons: ["sequential tools"] },
    },
  ],
  doctor: { enabled: true, running: null },
};

describe("models", () => {
  it("routing table highlights problem cells and marks local models", () => {
    const html = r(ModelsView, { report: models, manage: true });
    expect(html).toContain('data-testid="local-only"');
    expect(html).toContain("Local models only");
    expect(html).toContain('data-ok="false"');
    expect(html).toContain("T3 &lt; T2");
    expect(html).toContain("not routed"); // answer/lite has no route
    expect(html).toContain("1 routing problem");
    expect(html).toContain("Parallel tools");
    expect(html).toContain(" failed");
    expect(html).toContain("below declared");
    expect(html).toContain("Run doctor");
  });
  it("hides Run doctor without models.manage", () => {
    expect(r(ModelsView, { report: models, manage: false })).not.toContain("Run doctor");
  });
  it("a refused routing config is an error banner", () => {
    const html = r(ModelsView, { report: { ...models, routes: [], models: [], error: "unknown preset t9" }, manage: true });
    expect(html).toContain('data-testid="models-error"');
    expect(html).toContain("unknown preset t9");
    expect(html).not.toContain("routing-table");
  });
  it("a missing cell renders as not routed", () => {
    expect(r(RouteCell, { r: undefined })).toContain("not routed");
  });
});

const explain = (o: Partial<AccessExplain> = {}): AccessExplain => ({
  user: { key: "user:frank@contractor.test", email: "frank@contractor.test", display_name: "Frank", known: true, has_account: true },
  document: { doc_id: "d1", title: "Salary bands", uri: "https://drive.google.com/file/d/1/view", connector_id: "c", connector_name: "Drive" },
  visible: false,
  decision: "denied",
  summary: "Frank cannot see this document: the deny entry group:contractors matches.",
  allow: [{ key: "group:all@acme.test", kind: "group", display_name: "Everyone", resolved: true, matched: true, broad: "everyone", reach: 40 }],
  deny: [{ key: "group:contractors@acme.test", kind: "group", display_name: "Contractors", resolved: true, matched: true, broad: null }],
  paths: [
    {
      effect: "deny",
      key: "group:contractors@acme.test",
      special: null,
      via: [
        { key: "user:frank@contractor.test", display_name: "Frank", kind: "user", source: null },
        { key: "group:contractors@acme.test", display_name: "Contractors", kind: "group", source: "entra" },
      ],
    },
  ],
  ...o,
});

describe("access explain", () => {
  it("verdict banner says not visible with the summary and decision", () => {
    const html = r(VerdictBanner, { x: explain(), name: "Frank" });
    expect(html).toContain('data-visible="false"');
    expect(html).toContain("Frank cannot see");
    expect(html).toContain("A deny entry matches");
    expect(html).toContain("the deny entry group:contractors matches");
    expect(html).toContain('rel="noopener noreferrer nofollow"');
    expect(html).toContain('target="_blank"');
  });
  it("verdict banner for a visible document and an unknown person", () => {
    const html = r(VerdictBanner, { x: explain({ visible: true, decision: "allowed", user: { ...explain().user, known: false } }), name: "x" });
    expect(html).toContain('data-visible="true"');
    expect(html).toContain("can see");
    expect(html).toContain("unknown person");
  });
  it("path chain goes person → group → entry with the effect last", () => {
    const html = r(PathChain, { path: explain().paths[0], index: 1 });
    expect(html).toContain("Path 1: deny through Frank, then Contractors");
    expect(html.indexOf("Frank")).toBeLessThan(html.indexOf("Contractors"));
    expect(html).toContain("via entra");
    expect(html.replace(/<!-- -->/g, "")).toMatch(/>deny\s+entry</);
    expect(html).toContain("border-bad/50");
  });
  it("ACL lists highlight matches and flag broad entries", () => {
    const html = r(AclList, { title: "Allow entries", effect: "allow", entries: explain().allow });
    expect(html).toContain('data-matched="true"');
    expect(html).toContain("everyone group");
    expect(html).toContain("40 people");
    expect(r(AclList, { title: "Deny entries", effect: "deny", entries: [] })).toContain("No deny entries");
  });
  it("warns when the explanation disagrees with the authoritative check", () => {
    expect(r(ExplainResult, { x: explain({ consistent: false }) })).toContain("authoritative answer is: not visible");
    expect(r(ExplainResult, { x: explain({ paths: [] }) })).toContain("No path connects");
  });
  it("probes show a failing leak and the empty state", () => {
    const data = {
      passed: 0,
      failed: 1,
      unchecked: 0,
      items: [{ id: "p", user_key: "user:frank@contractor.test", doc_id: "d1", doc_title: "Salary", expect: "deny" as const, note: null, last_result: "fail" as const, last_visible: true, last_checked_at: null, created_at: "2026-12-01T00:00:00Z" }],
    };
    const props = { running: false, onRun: () => {}, confirm: null, deleting: null, onAsk: () => {}, onDelete: () => {} };
    const html = r(ProbesView, { data, ...props });
    expect(html).toContain("fail · leak");
    expect(html).toContain("1 failing");
    expect(html).toContain('href="/admin/access?user=frank%40contractor.test&amp;doc=d1"');
    expect(r(ProbesView, { data: { ...data, items: [], failed: 0 }, ...props })).toContain("No probes yet");
  });
});

describe("source links, oversharing, permissions, coverage", () => {
  it("SourceLink shows the URL and only links http(s)", () => {
    const ok = r(SourceLink, { uri: "https://acme.sharepoint.com/x.pdf" });
    expect(ok).toContain('href="https://acme.sharepoint.com/x.pdf"');
    expect(ok).toContain(">https://acme.sharepoint.com/x.pdf<");
    expect(ok).toContain('rel="noopener noreferrer nofollow"');
    const inert = r(SourceLink, { uri: "javascript:alert(1)" });
    expect(inert).not.toContain("<a");
    expect(inert).toContain('data-source-link="inert"');
    expect(r(SourceLink, { uri: null })).toBe("");
  });
  it("overshared row: reach, reasons with help text, sensitivity, explain link", () => {
    const it0: OversharedItem = {
      doc_id: "d1", title: "Salary bands", uri: "file:///srv/x.xlsx", connector_id: "c", connector_name: "Drive", connector_kind: "gdrive", doc_type: "policy",
      reach: 38, ratio: 0.95, score: 2, reasons: [{ kind: "everyone", key: "group:all@acme.test", reach: 38 }], sensitivity: [{ kind: "title", value: "salary" }], sensitive: true,
    };
    const html = wrap(h("table", null, h("tbody", null, h(OverRow, { it: it0, rank: 1, population: 40, threshold: { ratio: 0.5, large_group: 25 } }))));
    expect(html).toContain("38");
    expect(html).toContain("95%");
    expect(html).toContain("Everyone group");
    expect(html).toContain("Granted to an “everyone”");
    expect(html).toContain("“salary”");
    expect(html).toContain('href="/admin/access?doc=d1"');
    expect(html).not.toContain('href="file:');
  });
  it("unresolved entries explain they grant nothing; empty is reassuring", () => {
    const html = r(Unresolved, { items: [{ key: "group:x", effect: "deny", documents: 3, connectors: [{ id: "c", name: "Drive" }] }], total: 9 });
    expect(html).toContain("grants nothing");
    expect(html).toContain("of 9");
    expect(r(Unresolved, { items: [], total: 0 })).toContain("is known");
  });
  it("directory card reads the newest run (rev 2 shape); none configured explains why it matters", () => {
    const html = r(Directory, {
      sources: [{ source: "entra", schedule_cron: "0 */6 * * *", paused: false, runs: [{ status: "failed", stats: { users: 3 }, errors: ["token expired"], started_at: "2026-12-17T10:00:00Z", finished_at: null }] }],
    });
    expect(html).toContain("Microsoft Entra ID");
    expect(html).toContain("0 */6 * * *");
    expect(html).toContain("token expired");
    expect(html.replace(/<!-- -->/g, "")).toContain("users 3");
    expect(r(Directory, { sources: [] })).toContain("No directory sync is set up");
  });
  it("coverage: matrix, extraction counts, index error and empty", () => {
    const report: CoverageReport = {
      documents: 10,
      connectors: [{ id: "c", name: "Drive", kind: "gdrive", documents: 10, by_type: { contract: 4, "(none)": 6 } }],
      types: [{ doc_type: "contract", documents: 4, ok: 2, pending: 0, failed: 1, skipped: 0, unclassified: 0, missing: 1, stale: 0 }],
      facts: { total: 5, verified: 4, unverified: 1, disputed: 0 },
      failed: [{ doc_id: "d", title: "MSA", doc_type: "contract", error: "bad date", updated_at: null }],
      unverified_samples: [],
      index: { backend: "postgres", lexical: "bm25", writers: ["postgres"], reindex_pending: 2, stale: 0, last_indexed_at: null, error: "opensearch down" },
    };
    const html = r(CoverageView, { report });
    expect(html).toContain("no type yet");
    expect(html).toContain("bad date");
    expect(html).toContain("opensearch down");
    expect(html).toContain("2 documents");
    expect(html).toContain("Every extracted fact has a supporting quote");
    expect(r(CoverageView, { report: { ...report, documents: 0 } })).toContain("Nothing is indexed yet");
  });
});

describe("erasure and audit", () => {
  const now = Date.parse("2026-12-17T12:00:00Z");
  const reqs: ErasureRequest[] = [
    {
      id: "e1", kind: "user", reason: "subject_request", state: "running", subject_key: "user:x", subject: { email: "former@acme.test" }, requested_by: "alice@acme.test",
      requested_at: new Date(now - 30 * H).toISOString(), due_at: new Date(now - 6 * H).toISOString(), started_at: null, completed_at: null, overdue: true, error: null, receipt: null, receipt_digest: null,
    },
  ];
  it("requests show the subject, reason and an overdue badge", () => {
    const html = r(RequestTable, { items: reqs, open: null, onOpen: () => {}, now });
    expect(html).toContain("former@acme.test");
    expect(html).toContain("Data subject request");
    expect(html).toContain("Overdue by 6 h");
    expect(r(RequestTable, { items: [], open: null, onOpen: () => {}, now })).toContain("No erasure requests yet");
  });
  it("receipt verification spells out each check", () => {
    const good = r(VerifyOutcome, { v: { request_id: "e", digest_ok: true, receipt_digest: "x", subject_matches: null, remaining: { postgres: 0 }, verified: true } });
    expect(good).toContain("unchanged");
    expect(good).toContain("Subject not checked");
    expect(good).toContain("nothing remains");
    const bad = r(VerifyOutcome, { v: { request_id: "e", digest_ok: false, receipt_digest: "x", subject_matches: false, remaining: { opensearch: 2 }, verified: false } });
    expect(bad).toContain("was changed");
    expect(bad).toContain("different subject");
    expect(bad).toContain("opensearch 2");
  });
  it("chain verification result", () => {
    expect(r(VerifyResult, { r: { ok: true, rows: 57, head_seq: 57, redacted: 0, problems: [] } })).toContain("Chain intact: 57 entries checked up to #57");
    const bad = r(VerifyResult, { r: { ok: false, rows: 57, problems: ["seq 12 hash mismatch"] } });
    expect(bad).toContain('role="alert"');
    expect(bad).toContain("seq 12 hash mismatch");
  });
});

// ---------- against the mock API ----------

describe("admin endpoints against the mock", () => {
  const store = new Map<string, string>();
  beforeAll(() => {
    vi.stubGlobal("window", {
      localStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => void store.set(k, v), removeItem: (k: string) => void store.delete(k) },
      location: { origin: "http://localhost:3000" },
    });
  });
  async function apiAs(key: string) {
    vi.stubEnv("NEXT_PUBLIC_MOCK", "1");
    vi.resetModules();
    store.set("agentsearch.mock.cookie", key);
    return (await import("@/lib/api")).api;
  }
  it("admin gets the setup checklist and the role from /v1/me", async () => {
    const api = await apiAs("ask_admin_test");
    const s = await api.setup();
    expect(s.steps.map((x) => x.id)).toEqual(["idp", "directory", "source", "permissions", "models", "probes", "oversharing", "retention", "roles", "audit"]);
    expect((await api.me()).role).toBe("admin");
  });
  it("auditor reads the audit log but not models", async () => {
    const api = await apiAs("auditor_x1234567");
    expect((await api.me()).role).toBe("auditor");
    expect((await api.audit({})).rows.length).toBeGreaterThan(0);
    await expect(api.models()).rejects.toMatchObject({ status: 403 });
  });
  it("explain: the contractor is denied the payroll-like document or allowed through everyone", async () => {
    const api = await apiAs("secadmin_x1234567");
    const docs = await api.accessDocuments("Salary");
    expect(docs.length).toBeGreaterThan(0);
    const x = await api.accessExplain("frank@contractor.test", docs[0].doc_id);
    expect(typeof x.visible).toBe("boolean");
    expect(x.summary.length).toBeGreaterThan(10);
    const unknown = await api.accessExplain("nobody@nowhere.test", docs[0].doc_id);
    expect(unknown.user.known).toBe(false);
  });
});

describe("auditor navigation", () => {
  it("auditors get no content features, only settings (and the admin console)", async () => {
    const { canUse } = await import("@/lib/scopes");
    const aud = { tenant_id: "t", user_id: "u", email: "a@x", principals: [], role: "auditor", kind: "human" } as never;
    for (const f of ["chat", "search", "research", "monitors", "connectors"] as const) expect(canUse(aud, f)).toBe(false);
    expect(canUse(aud, "settings")).toBe(true);
  });
});
