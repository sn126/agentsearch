import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { Segmented, TierSelect } from "@/components/ui";
import { ConnectorRow } from "@/components/connectors/ConnectorRow";
import { affordableTiers, bindingBudget, disabledTiers, failureText, pickTier } from "@/lib/budget";
import { documentsText, humanCron, relativeTime, runSummary, skipReasonText, syncRunSince } from "@/lib/connectors";
import { emptyStream, isRunDone, streamReducer, viewFor } from "@/lib/useRunStream";
import type { BudgetInfo, Connector, RunEvent } from "@/lib/types";

const ev = (seq: number, type: string, data: Record<string, unknown>): RunEvent => ({ seq, type, data });

describe("two chat messages in one session", () => {
  it("the second run starts empty: not done, no stale trace/answer, Stop would show", () => {
    let s = emptyStream;
    // run 1 streams and finishes
    for (const e of [ev(0, "state", { state: "running" }), ev(1, "delta", { text: "first answer" }), ev(2, "final", { status: "completed" })])
      s = streamReducer(s, { runId: "run-1", t: "event", e });
    s = streamReducer(s, { runId: "run-1", t: "closed" });
    expect(isRunDone(viewFor(s, "run-1"))).toBe(true);

    // the UI switches to run 2 before any run-2 event arrived
    const v2 = viewFor(s, "run-2");
    expect(isRunDone(v2)).toBe(false);
    expect(v2.answer).toBe("");
    expect(v2.events).toEqual([]);
    expect(v2.state).toBe("connecting");

    // run 2 streams its own answer; a late event of run 1 must not leak in
    s = streamReducer(s, { runId: "run-2", t: "event", e: ev(0, "state", { state: "running" }) });
    s = streamReducer(s, { runId: "run-2", t: "event", e: ev(1, "delta", { text: "second " }) });
    expect(isRunDone(viewFor(s, "run-2"))).toBe(false);
    expect(viewFor(s, "run-2").answer).toBe("second ");
    s = streamReducer(s, { runId: "run-2", t: "event", e: ev(2, "delta", { text: "answer" }) });
    s = streamReducer(s, { runId: "run-2", t: "event", e: ev(3, "final", { status: "completed" }) });
    const done = viewFor(s, "run-2");
    expect(done.answer).toBe("second answer");
    expect(isRunDone(done)).toBe(true);
    // asking for run 1 now yields nothing stale either
    expect(isRunDone(viewFor(s, "run-1"))).toBe(false);
    expect(viewFor(s, null).answer).toBe("");
  });

  describe("against the mock API", () => {
    beforeAll(() => {
      const store = new Map<string, string>([["agentsearch.mock.cookie", "ask_admin_test"]]);
      vi.stubGlobal("window", {
        localStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => store.set(k, v), removeItem: (k: string) => store.delete(k) },
      });
      vi.stubEnv("NEXT_PUBLIC_MOCK", "1");
      vi.resetModules();
    });
    it("sends two messages; each shows streaming, then its own answer", async () => {
      const { api } = await import("@/lib/api");
      const sess = await api.createSession("t");
      let state = emptyStream;
      for (const text of ["first question", "second question"]) {
        const { run_id } = await api.sendMessage(sess.id, text, "base");
        expect(isRunDone(viewFor(state, run_id))).toBe(false); // before any event of this run
        const ctl = new AbortController();
        let sawStreaming = false;
        await api.followRun(run_id, (e) => {
          state = streamReducer(state, { runId: run_id, t: "event", e });
          const v = viewFor(state, run_id);
          if (v.answer && !isRunDone(v)) sawStreaming = true;
        }, ctl.signal);
        state = streamReducer(state, { runId: run_id, t: "closed" });
        const v = viewFor(state, run_id);
        expect(sawStreaming).toBe(true);
        expect(isRunDone(v)).toBe(true);
        expect(v.answer).toContain(text.slice(0, 20));
      }
    }, 30_000);
  });
});

describe("budget failures and tiers", () => {
  const eff = { scope: "tenant", limit_usd: 10, spent_usd: 9.7, reserved_usd: 0, remaining_usd: 0.3 };
  it("budget_exhausted gets the specific message with limit and remaining", () => {
    const t = failureText({ code: "budget_exhausted", message: "x" }, eff);
    expect(t).toContain("Your workspace has used its $10 budget for this month. Ask an admin to raise it.");
    expect(t).toContain("$0.30 remains of $10");
  });
  it("uses 402 details over the cached budget; user scope says 'You have'", () => {
    const t = failureText({ code: "budget_exhausted", message: "x" }, eff, { scope: "user:1", remaining_usd: 0 });
    expect(t.startsWith("You have used its")).toBe(true);
  });
  it("other codes show their own message", () => {
    expect(failureText({ code: "tool_failed", message: "Search timed out" }, eff)).toBe("Search timed out");
  });
  const info: BudgetInfo = { rows: [], effective: eff, affordable_tiers: ["lite", "base"] };
  it("disables unaffordable tiers with a reason and keeps a usable selection", () => {
    expect(affordableTiers(info)).toEqual(["lite", "base"]);
    const d = disabledTiers(info);
    expect(Object.keys(d).sort()).toEqual(["core", "pro"]);
    expect(d.pro).toMatch(/Not enough budget/);
    expect(pickTier("pro", info)).toBe("base");
    expect(pickTier("lite", info)).toBe("lite");
    const html = renderToStaticMarkup(createElement(TierSelect, { value: "base", onChange: () => {}, disabled: d }));
    expect(html.match(/disabled=""/g)?.length).toBe(2);
    expect(html).toContain("Not enough budget for the pro tier");
  });
  it("all tiers when unlimited or the backend is older", () => {
    expect(disabledTiers(undefined)).toEqual({});
    expect(disabledTiers({ rows: [], effective: null, affordable_tiers: null })).toEqual({});
  });
  it("binding scope falls back to the row with least remaining", () => {
    const b = bindingBudget({
      rows: [
        { scope: "user:a", limit_usd: null, spent_usd: 1 },
        { scope: "tenant", limit_usd: 10, spent_usd: 7, reserved_usd: 0.6 },
      ],
      effective: null,
      affordable_tiers: null,
    });
    expect(b?.scope).toBe("tenant");
    expect(b?.remaining_usd).toBeCloseTo(2.4);
  });
  it("Segmented renders plain without disabled", () => {
    expect(renderToStaticMarkup(createElement(Segmented, { legend: "L", name: "n", options: ["a"], value: "a", onChange: () => {} }))).not.toContain("disabled");
  });
});

describe("connectors page", () => {
  const c: Connector = {
    id: "c1",
    kind: "files",
    name: "Team docs",
    config: { root: "/srv/x" },
    schedule_cron: "*/15 * * * *",
    status: "active",
    created_at: "2026-12-01T00:00:00Z",
    last_run: { id: "r1", status: "completed", started_at: "2026-12-12T10:00:00Z", finished_at: "2026-12-12T10:01:00Z", docs_upserted: 14, docs_deleted: 1, errors: 0 },
  };
  const render = (admin: boolean) =>
    renderToStaticMarkup(
      createElement(QueryClientProvider, { client: new QueryClient() }, createElement(ConnectorRow, { c, admin })),
    );
  it("admin sees all actions", () => {
    const html = render(true);
    for (const t of ["Sync now", "Pause", "Edit", "Delete"]) expect(html).toContain(`>${t}<`);
    expect(html).toContain("14 upserted, 1 deleted");
    expect(html).toContain("every 15 min");
  });
  it("member sees the status read-only, with no actions", () => {
    const html = render(false);
    for (const t of ["Sync now", "Pause", "Resume", "Edit", "Delete"]) expect(html).not.toContain(`>${t}<`);
    expect(html).toContain("Team docs");
    expect(html).toContain("14 upserted");
  });
  it("humanises schedules and times", () => {
    expect(humanCron("*/15 * * * *")).toBe("every 15 min");
    expect(humanCron("0 * * * *")).toBe("hourly");
    expect(humanCron("0 3 * * *")).toBe("daily at 03:00 UTC");
    expect(humanCron("")).toBe("manual only");
    const now = Date.parse("2026-12-12T12:00:00Z");
    expect(relativeTime("2026-12-12T11:55:00Z", now)).toBe("5min ago");
    expect(relativeTime("2026-12-12T12:10:00Z", now)).toBe("in 10min");
    expect(relativeTime(null)).toBe("never");
  });
  it("sync polling waits for a run newer than the previous one", () => {
    const old = { id: "r1", status: "completed", started_at: "", finished_at: "", docs_upserted: 0, docs_deleted: 0, errors: 0 };
    expect(syncRunSince([old], "r1")).toBeNull();
    expect(syncRunSince([{ ...old, id: "r2", status: "running" }, old], "r1")?.id).toBe("r2");
    expect(syncRunSince([], null)).toBeNull();
  });
});

describe("mock API shapes", () => {
  it("402 budget_exhausted carries details; member connector writes are 403", async () => {
    const store = new Map<string, string>([["agentsearch.mock.cookie", "ask_low_budget"]]);
    vi.stubGlobal("window", {
      localStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => store.set(k, v), removeItem: (k: string) => store.delete(k) },
    });
    vi.stubEnv("NEXT_PUBLIC_MOCK", "1");
    vi.resetModules();
    const { api, ApiError } = await import("@/lib/api");
    const b = await api.budget();
    expect(b.affordable_tiers).toEqual(["lite", "base"]);
    const sess = await api.createSession("t");
    const e = await api.sendMessage(sess.id, "hi", "pro").catch((x) => x);
    expect(e).toBeInstanceOf(ApiError);
    expect(e.status).toBe(402);
    expect(e.code).toBe("budget_exhausted");
    expect(e.details).toMatchObject({ scope: "tenant", required_usd: 3 });
    store.set("agentsearch.mock.cookie", "member_key");
    const m = await api.syncConnector("conn-files").catch((x) => x);
    expect(m.status).toBe(403);
    expect((await api.listConnectors()).connectors.length).toBeGreaterThan(0);
  });
});

describe("connector details helpers", () => {
  it("maps reason codes to plain text", () => {
    expect(skipReasonText("no_text")).toBe("PDF has no text layer");
    expect(skipReasonText("too_large")).toBe("Too large");
    expect(skipReasonText("export_refused")).toBe("Google won't export this file");
    expect(skipReasonText("unsupported")).toBe("File type not supported yet");
    expect(skipReasonText("unreadable")).toBe("File is damaged or password-protected");
    expect(skipReasonText("weird")).toBe("weird");
  });
  it("formats document counts", () => {
    expect(documentsText(1)).toBe("1 document");
    expect(documentsText(0)).toBe("0 documents");
    expect(documentsText(1234)).toBe("1,234 documents");
  });
  it("mentions skipped files in the run summary only when there are some", () => {
    const r = { id: "r", status: "completed", started_at: "", finished_at: null, docs_upserted: 12, docs_deleted: 0, errors: 0 };
    expect(runSummary(r)).toBe("12 upserted, 0 deleted");
    expect(runSummary({ ...r, docs_skipped: 5 })).toBe("12 upserted, 0 deleted, 5 not indexed");
  });
});
