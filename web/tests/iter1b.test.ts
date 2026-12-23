import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { ScopeGate } from "@/components/ScopeGate";
import { SecretOnce } from "@/components/SecretOnce";
import { DeleteConfirm, ServiceRow } from "@/components/settings/ServiceAccounts";
import { auditParams, dayBound, normaliseAudit, pagerCursor, pagerNext, pagerPrev, pagerStart } from "@/lib/audit";
import { canUse, normaliseScopes } from "@/lib/scopes";
import { secretDismiss, secretReveal } from "@/lib/signup";
import type { Me, ServiceAccount } from "@/lib/types";

const me = (o: Partial<Me>): Me => ({ tenant_id: "t", user_id: "u", email: "bot@service.acme", principals: [], role: "member", ...o });

beforeAll(() => {
  const store = new Map<string, string>();
  vi.stubGlobal("window", {
    localStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => store.set(k, v), removeItem: (k: string) => store.delete(k) },
  });
  vi.stubEnv("NEXT_PUBLIC_MOCK", "1");
  vi.resetModules();
});

async function apiAs(key: string) {
  const auth = await import("@/lib/auth");
  void auth;
  window.localStorage.setItem("agentsearch.mock.cookie", key);
  return (await import("@/lib/api")).api;
}

describe("audit filters and pagination", () => {
  it("builds the query string from set filters only", () => {
    expect(auditParams({})).toBe("");
    expect(auditParams({ user_id: "u1", action: "search", doc_id: undefined }, "20")).toBe("?user_id=u1&action=search&cursor=20");
    expect(dayBound("2026-12-01", false)).toBe("2026-12-01T00:00:00.000Z");
    expect(dayBound("2026-12-01", true)).toBe("2026-12-01T23:59:59.999Z");
    expect(dayBound("", true)).toBeUndefined();
  });

  it("normalises doc_ids+titles and docs forms, and the denied count", () => {
    const page = normaliseAudit({
      items: [
        { id: "1", at: "2026-12-01T00:00:00Z", actor_user_id: "u", email: "a@x", action: "search", doc_ids: ["d1", "d2"], doc_titles: ["One", null], denied_count: 2 },
        { id: "2", at: "2026-12-01T00:00:00Z", user_id: "u", user_email: "a@x", actor_kind: "service", action: "chat", docs: [{ doc_id: "d3", title: "Three" }] },
      ],
      next_cursor: "c1",
    });
    expect(page.rows[0].docs).toEqual([{ doc_id: "d1", title: "One" }, { doc_id: "d2", title: null }]);
    expect(page.rows[0].denied_count).toBe(2);
    expect(page.rows[1].actor_kind).toBe("service");
    expect(page.next_cursor).toBe("c1");
  });

  it("pager moves forward and back by cursor", () => {
    let p = pagerStart;
    expect(pagerCursor(p)).toBeNull();
    p = pagerNext(p, "20");
    p = pagerNext(p, "40");
    expect(pagerCursor(p)).toBe("40");
    p = pagerPrev(p);
    expect(pagerCursor(p)).toBe("20");
    expect(pagerNext(p, null)).toBe(p);
    expect(pagerCursor(pagerPrev(pagerPrev(pagerPrev(p))))).toBeNull();
  });

  it("mock API: paginates 57 rows, filters by user, doc, action and dates, handles empty", async () => {
    const api = await apiAs("ask_admin_test");
    const first = await api.audit({});
    expect(first.rows).toHaveLength(20);
    expect(first.next_cursor).toBe("20");
    const second = await api.audit({}, first.next_cursor);
    const third = await api.audit({}, second.next_cursor);
    expect(third.rows).toHaveLength(17);
    expect(third.next_cursor).toBeNull();
    expect(new Set([...first.rows, ...second.rows, ...third.rows].map((r) => r.id)).size).toBe(57);

    const uid = first.rows[0].user_id!;
    const byUser = await api.audit({ user_id: uid });
    expect(byUser.rows.every((r) => r.user_id === uid)).toBe(true);
    const docRow = first.rows.find((r) => r.docs.length)!;
    const byDoc = await api.audit({ doc_id: docRow.docs[0].doc_id });
    expect(byDoc.rows.length).toBeGreaterThan(0);
    expect(byDoc.rows.every((r) => r.docs.some((d) => d.doc_id === docRow.docs[0].doc_id))).toBe(true);
    expect((await api.audit({ action: "chat" })).rows.every((r) => r.action === "chat")).toBe(true);
    const since = first.rows[10].at;
    const recent = await api.audit({ since });
    expect(recent.rows.every((r) => r.at >= since)).toBe(true);
    expect((await api.audit({ action: "nope" })).rows).toEqual([]);

    const csv = await api.auditCsv({ action: "chat" });
    expect(csv.split("\n")[0]).toBe("at,user,action,query,documents,denied_count");
    expect(csv.trim().split("\n").length - 1).toBe((await api.audit({ action: "chat" })).rows.length);

    const empty = await (await apiAs("ask_empty_admin")).audit({});
    expect(empty).toEqual({ rows: [], next_cursor: null });
  });

  it("members get 403 on the audit endpoints", async () => {
    const api = await apiAs("member_x");
    await expect(api.audit({})).rejects.toMatchObject({ status: 403 });
  });
});

describe("service account key is shown once", () => {
  it("the create response carries the key; the list never does", async () => {
    const api = await apiAs("ask_admin_test");
    const created = await api.createServiceAccount({ name: "once-bot", groups: ["eng"], scopes: ["search"], monthly_budget_usd: 2 });
    expect(created.api_key).toMatch(/^ask_/);
    const list = await api.listServiceAccounts();
    const row = list.find((s) => s.id === created.user_id)!;
    expect(row).toMatchObject({ name: "once-bot", groups: ["eng"], scopes: ["search"], monthly_budget_usd: 2, keys: 1 });
    expect(JSON.stringify(list)).not.toContain(created.api_key);
    const keys = await api.listServiceAccountKeys(row.id);
    expect(JSON.stringify(keys)).not.toContain(created.api_key);
  });

  it("rotation mints a second key, then the old one can be revoked", async () => {
    const api = await apiAs("ask_admin_test");
    const [sa] = await api.listServiceAccounts();
    const before = (await api.listServiceAccountKeys(sa.id)).filter((k) => !k.revoked_at);
    const fresh = await api.createServiceAccountKey(sa.id);
    expect(fresh.api_key).toMatch(/^ask_/);
    for (const k of before) await api.revokeServiceAccountKey(sa.id, k.id);
    const after = (await api.listServiceAccountKeys(sa.id)).filter((k) => !k.revoked_at);
    expect(after.map((k) => k.id)).toEqual([fresh.id]);
  });

  it("validation errors surface from the mock", async () => {
    const api = await apiAs("ask_admin_test");
    await expect(api.createServiceAccount({ name: "Bad Name", groups: [], scopes: ["search"] })).rejects.toMatchObject({ status: 422 });
    await expect(api.createServiceAccount({ name: "no-scopes", groups: [], scopes: [] })).rejects.toMatchObject({ status: 422 });
  });

  it("the secret renders while held and is gone after dismissal; `*` subsumes other scopes", () => {
    let st = secretReveal("ask_SECRET123");
    const html = (secret: string) => renderToStaticMarkup(createElement(SecretOnce, { title: "API key", secret, onDone: () => {} }));
    expect(html(st.secret!)).toContain("ask_SECRET123");
    expect(html(st.secret!)).toContain("will not be shown again");
    st = secretDismiss();
    expect(st.secret).toBeNull();
    expect(normaliseScopes(["search", "*"])).toEqual(["*"]);
    expect(normaliseScopes(["search", "chat"])).toEqual(["search", "chat"]);
  });
});

describe("scope gating for a service account", () => {
  it("canUse follows kind and scopes; humans and unknown me are unrestricted", () => {
    const svc = me({ kind: "service", scopes: ["search", "chat"] });
    expect(canUse(svc, "search")).toBe(true);
    expect(canUse(svc, "chat")).toBe(true);
    expect(canUse(svc, "research")).toBe(false);
    expect(canUse(svc, "connectors")).toBe(false);
    expect(canUse(svc, "settings")).toBe(false);
    expect(canUse(me({ kind: "service", scopes: ["*"] }), "monitors")).toBe(true);
    expect(canUse(me({ kind: "service", scopes: ["connectors:read"] }), "connectors")).toBe(true);
    expect(canUse(me({ kind: "human", scopes: ["*"] }), "settings")).toBe(true);
    expect(canUse(me({}), "research")).toBe(true);
    expect(canUse(undefined, "research")).toBe(true);
  });

  it("ScopeGate shows the notice instead of the page when the scope is missing", () => {
    const svc = me({ kind: "service", scopes: ["search"] });
    const render = (feature: "search" | "research") => renderToStaticMarkup(createElement(ScopeGate, { feature, me: svc }, createElement("main", null, "PAGE BODY")));
    expect(render("search")).toContain("PAGE BODY");
    const blocked = render("research");
    expect(blocked).not.toContain("PAGE BODY");
    expect(blocked).toContain("service account");
    expect(blocked).toContain("research");
  });

  it("mock: /v1/me reports kind and scopes; routes outside the scopes answer 403 insufficient_scope", async () => {
    const api = await apiAs("svc_search");
    const m = await api.me();
    expect(m).toMatchObject({ kind: "service", scopes: ["search"], role: "member" });
    await expect(api.search({ objective: "q", queries: ["q"], mode: "fast" })).resolves.toBeTruthy();
    await expect(api.listMonitors()).rejects.toMatchObject({ status: 403, code: "insufficient_scope" });
    await expect(api.createSession()).rejects.toMatchObject({ status: 403, code: "insufficient_scope" });
    await expect(api.listMembers()).rejects.toMatchObject({ status: 403 });
    expect((await (await apiAs("ask_admin_test")).me()).kind).toBe("human");
  });
});

describe("delete confirm", () => {
  const sa: ServiceAccount = { id: "s1", name: "ci-indexer", email: "ci-indexer@service.acme", groups: ["eng"], scopes: ["search"], monthly_budget_usd: 5, spent_usd: 3.72, last_used_at: null, keys: 1, created_at: "2026-12-01T00:00:00Z" };
  const row = (confirming: boolean) =>
    renderToStaticMarkup(
      createElement("table", null, createElement("tbody", null, createElement(ServiceRow, { sa, editing: false, confirming, busy: false, onEdit() {}, onCancelEdit() {}, onSave() {}, onRotate() {}, onAsk() {}, onCancel() {}, onDelete() {} }))),
    );

  it("Delete only asks; the destructive button appears in the page after asking", () => {
    const idle = row(false);
    expect(idle).toContain("Delete ci-indexer");
    expect(idle).not.toContain("Yes, delete");
    const asking = row(true);
    expect(asking).toContain("Yes, delete");
    expect(asking).toContain("Cancel");
    expect(asking).toContain("Confirm deleting ci-indexer");
    expect(renderToStaticMarkup(createElement(DeleteConfirm, { name: "x", busy: true, onDelete() {}, onCancel() {} }))).toContain("Deleting…");
  });

  it("shows spend against the budget, and never uses window.confirm or alert", () => {
    expect(row(false)).toContain("$3.72");
    expect(row(false)).toContain("of $5.00");
    for (const f of ["components/settings/ServiceAccounts.tsx", "components/settings/AuditTab.tsx", "app/(app)/settings/page.tsx"])
      expect(readFileSync(f, "utf8")).not.toMatch(/window\.(confirm|alert)|\bconfirm\(|\balert\(/);
  });

  it("mock: delete removes the account", async () => {
    const api = await apiAs("ask_admin_test");
    const c = await api.createServiceAccount({ name: "to-delete", groups: [], scopes: ["chat"] });
    await api.deleteServiceAccount(c.user_id);
    expect((await api.listServiceAccounts()).some((s) => s.id === c.user_id)).toBe(false);
  });
});
