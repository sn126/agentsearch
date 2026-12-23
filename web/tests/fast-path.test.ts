// Search-first fast path: instant sources, routing, research progress, "Research deeper", autocomplete.
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { listedSources, SourceCards } from "@/components/chat/InstantSources";
import { ProgressSteps } from "@/components/chat/ProgressSteps";
import { PathBadge, ResearchDeeper } from "@/components/chat/ChatThread";
import { buildLookup } from "@/components/Citations";
import { normaliseSend } from "@/lib/api";
import { isWeakAnswer, progressSteps, routeOf } from "@/lib/progress";
import { applySuggestion, caretEdges, completePhrase, currentWord, matchPieces, suggestable, suggestKey } from "@/lib/suggest";
import type { RunEvent, Source } from "@/lib/types";
import { emptyStream, streamReducer, viewFor } from "@/lib/useRunStream";

let seq = 0;
const ev = (type: string, data: object): RunEvent => ({ seq: seq++, type, data: data as Record<string, unknown> });
const src = (n: number, extra: Partial<Source> = {}): Source => ({
  sid: `S${n}`,
  doc_id: `files:doc${n}.md`,
  doc_version: 1,
  chunk_ids: [],
  title: `Doc ${n} revenue`,
  excerpt: `Revenue grew in quarter ${n} … more text`,
  source_name: "Company files",
  source_kind: "files",
  ...extra,
});

describe("routeOf", () => {
  it("reads the routing state event, else infers research from tool calls", () => {
    expect(routeOf([ev("state", { state: "routing", path: "quick", reason: "direct" })])).toEqual({ path: "quick", reason: "direct" });
    expect(routeOf([ev("state", { state: "running" }), ev("tool_call", { name: "search" })])).toEqual({ path: "research" });
    expect(routeOf([ev("state", { state: "running" })])).toEqual({});
  });
});

describe("progressSteps", () => {
  it("instant sources before any event", () => {
    expect(progressSteps({ events: [], answer: "", done: false, instantCount: 3 })).toEqual([
      { key: "found", label: "Found 3 sources", state: "active" },
    ]);
    expect(progressSteps({ events: [], answer: "", done: false })).toEqual([]);
  });

  it("walks a research run: found, planning, tools with details, writing; the last one is active", () => {
    seq = 0;
    const events = [
      ev("state", { state: "routing", path: "research", reason: "list" }),
      ev("source", src(1)),
      ev("source", src(2)),
      ev("state", { state: "running" }),
    ];
    let steps = progressSteps({ events, answer: "", done: false });
    expect(steps.map((s) => [s.label, s.state])).toEqual([
      ["Found 2 sources", "done"],
      ["Planning", "active"],
    ]);
    events.push(
      ev("tool_call", { name: "search", input: { objective: "renewals that slipped" } }),
      ev("tool_result", { name: "search", n_results: 7 }),
      ev("source", src(3)), // found by the loop: not an instant source
      ev("tool_call", { name: "search", input: { objective: "renewals that slipped" } }), // repeated: one line
      ev("tool_call", { name: "list_documents", input: { title_terms: ["report", "plan"] } }),
      ev("tool_result", { name: "list_documents", n_results: 1 }),
      ev("tool_call", { name: "extract", input: { doc_ids: ["a", "b", "c"] } }),
    );
    steps = progressSteps({ events, answer: "", done: false });
    expect(steps.map((s) => s.label)).toEqual([
      "Found 2 sources",
      "Planning",
      "Searching: renewals that slipped",
      "Listing documents: report, plan",
      "Reading 3 documents",
    ]);
    expect(steps[2].detail).toBe("7 results");
    expect(steps[3].detail).toBe("1 result");
    expect(steps.at(-1)?.state).toBe("active");
    expect(steps.slice(0, -1).every((s) => s.state === "done")).toBe(true);

    steps = progressSteps({ events, answer: "Partial", done: false });
    expect(steps.at(-1)).toMatchObject({ label: "Writing the answer", state: "active" });
    expect(progressSteps({ events, answer: "Done", done: true }).every((s) => s.state === "done")).toBe(true);
  });

  it("clips a long objective and names unknown tools readably", () => {
    seq = 0;
    const long = "x".repeat(300);
    const steps = progressSteps({ events: [ev("tool_call", { name: "search", input: { objective: long } }), ev("tool_call", { name: "fetch_page", input: {} })], answer: "", done: false });
    expect(steps.find((s) => s.label.startsWith("Searching"))!.label.length).toBeLessThan(110);
    expect(steps.at(-1)?.label).toBe("Fetch page");
  });
});

describe("isWeakAnswer", () => {
  const good = "Q3 revenue was $4.2M, up 18% quarter over quarter [S1]. Three enterprise renewals slipped into Q4, but expansion offset most of it [S2].";
  it("is weak on low/none confidence, no citations, not-found wording, or a short answer", () => {
    expect(isWeakAnswer(good)).toBe(false);
    expect(isWeakAnswer(good, { answer: { citations: [], reasoning: "", confidence: "high" } })).toBe(false);
    expect(isWeakAnswer(good, { answer: { citations: [], reasoning: "", confidence: "low" } })).toBe(true);
    expect(isWeakAnswer(good.replace(/\[S\d\]/g, ""))).toBe(true);
    expect(isWeakAnswer(`I could not find anything about that in your sources. ${good}`)).toBe(true);
    expect(isWeakAnswer("Yes [S1].")).toBe(true);
    expect(isWeakAnswer("")).toBe(true);
  });
});

describe("instant sources seed the live view", () => {
  it("[Sn] resolve before the stream replays them, and replays do not duplicate", () => {
    seq = 0;
    const instant = [src(1), src(2)];
    let s = emptyStream;
    for (const e of [ev("state", { state: "routing", path: "quick" }), ev("source", src(1)), ev("source", src(2)), ev("state", { state: "running" })])
      s = streamReducer(s, { runId: "r", t: "event", e });
    const v = viewFor(s, "r");
    const merged = { ...Object.fromEntries(instant.map((x) => [x.sid, x])), ...v.sources };
    expect(Object.keys(merged)).toEqual(["S1", "S2"]);
    expect(listedSources(buildLookup(merged)).map((x) => x.sid)).toEqual(["S1", "S2"]);
  });

  it("lists sources in sid order and never redacted ones", () => {
    const lookup = buildLookup([src(10), src(2), src(1)], {
      answer: { citations: [{ sid: "S2", doc_id: "files:doc2.md", doc_version: 1, excerpt: null }], reasoning: "", confidence: "high" },
    });
    expect(listedSources(lookup).map((x) => x.sid)).toEqual(["S1", "S10"]);
  });

  it("normaliseSend tolerates an older backend", () => {
    expect(normaliseSend({ run_id: "r" }, "s1")).toEqual({ run_id: "r", session_id: "s1", path: undefined, reason: undefined, sources: [] });
    expect(normaliseSend({ run_id: "r", session_id: "s2", path: "research", reason: "x", sources: [src(1)] }, null).path).toBe("research");
  });
});

describe("source cards, badges and Research deeper", () => {
  it("cards link files in-app and Drive out, with highlighted question words", () => {
    const html = renderToStaticMarkup(
      createElement(SourceCards, {
        sources: [
          { ...src(1) },
          { ...src(2), title: "Plan", source_kind: "gdrive", source_name: "Shared Drive", external_url: "https://docs.google.com/x" },
        ],
        q: "How did revenue grow?",
      }),
    );
    expect(html).toContain('href="/documents/files%3Adoc1.md#q=');
    // a card with an in-app document never auto-links the connector URL (it is on the document page behind a click)
    expect(html).not.toContain('href="https://docs.google.com/x"');
    expect(html).toMatch(/<mark[^>]*>Revenue<\/mark>/);
    expect(html).toContain("Shared Drive");
  });

  it("shows the first row and a toggle for the rest", () => {
    const html = renderToStaticMarkup(createElement(SourceCards, { sources: [1, 2, 3, 4, 5].map((n) => src(n)), q: "" }));
    expect(html.match(/<li/g)?.length).toBe(3);
    expect(html).toContain("Show 2 more sources");
  });

  it("badges say Quick answer / Researching / Researched", () => {
    expect(renderToStaticMarkup(createElement(PathBadge, { path: "quick" }))).toContain("Quick answer");
    expect(renderToStaticMarkup(createElement(PathBadge, { path: "research", live: true }))).toContain("Researching");
    expect(renderToStaticMarkup(createElement(PathBadge, { path: "research" }))).toContain("Researched");
    expect(renderToStaticMarkup(createElement(PathBadge, {}))).toContain("Answer");
  });

  it("Research deeper is prominent for weak answers and disabled when the tier is blocked", () => {
    const go = () => {};
    const strong = renderToStaticMarkup(createElement(ResearchDeeper, { action: { go }, weak: true }));
    expect(strong).toContain("btn-primary");
    expect(strong).toContain("may be incomplete");
    const subtle = renderToStaticMarkup(createElement(ResearchDeeper, { action: { go }, weak: false }));
    expect(subtle).not.toContain("btn-primary");
    const blocked = renderToStaticMarkup(createElement(ResearchDeeper, { action: { go, blocked: "Over budget" }, weak: false }));
    expect(blocked).toContain("disabled");
    expect(blocked).toContain('title="Over budget"');
  });

  it("progress steps are an accessible live list", () => {
    const html = renderToStaticMarkup(
      createElement(ProgressSteps, { steps: [{ key: "a", label: "Planning", state: "done" }, { key: "b", label: "Searching: x", detail: "3 results", state: "active" }] }),
    );
    expect(html).toContain('aria-live="polite"');
    expect(html).toContain("(in progress)");
    expect(html).toContain("3 results");
  });
});

describe("autocomplete: key state machine", () => {
  const st = (open: boolean, active: number, count = 3) => ({ open, active, count });
  it("moves through the options and back to the box", () => {
    expect(suggestKey(st(true, -1), { key: "ArrowDown" })).toEqual({ handled: true, open: true, active: 0 });
    expect(suggestKey(st(true, 1), { key: "ArrowDown" })).toEqual({ handled: true, open: true, active: 2 });
    expect(suggestKey(st(true, 2), { key: "ArrowDown" })).toEqual({ handled: true, open: true, active: -1 });
    expect(suggestKey(st(true, -1), { key: "ArrowUp" })).toEqual({ handled: true, open: true, active: 2 });
    expect(suggestKey(st(true, 0), { key: "ArrowUp" })).toEqual({ handled: true, open: true, active: -1 });
  });
  it("opens a closed list on ArrowDown, but ArrowUp does nothing there", () => {
    expect(suggestKey(st(false, -1), { key: "ArrowDown" })).toEqual({ handled: true, open: true, active: 0 });
    expect(suggestKey(st(false, -1), { key: "ArrowUp" })).toEqual({ handled: false });
    expect(suggestKey(st(false, -1, 0), { key: "ArrowDown" })).toEqual({ handled: false });
  });
  it("Enter picks the active option; with none active it keeps its meaning", () => {
    expect(suggestKey(st(true, 1), { key: "Enter" })).toEqual({ handled: true, select: 1 });
    expect(suggestKey(st(true, -1), { key: "Enter" })).toEqual({ handled: false });
    expect(suggestKey(st(false, 1), { key: "Enter" })).toEqual({ handled: false });
    expect(suggestKey(st(true, 1), { key: "Enter", shift: true })).toEqual({ handled: false }); // Shift+Enter: newline
    expect(suggestKey(st(true, 1), { key: "Enter", composing: true })).toEqual({ handled: false });
  });
  it("Escape closes an open list only", () => {
    expect(suggestKey(st(true, 1), { key: "Escape" })).toEqual({ handled: true, open: false, active: -1 });
    expect(suggestKey(st(false, -1), { key: "Escape" })).toEqual({ handled: false });
  });
  it("in a multi-line text, arrows only leave from the first/last line", () => {
    const v = "line one\nline two";
    expect(caretEdges(v, 3)).toEqual({ up: true, down: false });
    expect(caretEdges(v, v.length)).toEqual({ up: false, down: true });
    expect(suggestKey(st(true, -1), { key: "ArrowDown" }, caretEdges(v, 3))).toEqual({ handled: false });
    expect(suggestKey(st(true, -1), { key: "ArrowUp" }, caretEdges(v, v.length))).toEqual({ handled: false });
    expect(suggestKey(st(true, -1), { key: "Tab" })).toEqual({ handled: false });
  });
  it("only short single-line text gets suggestions", () => {
    expect(suggestable("revenue")).toBe(true);
    expect(suggestable("a\nb")).toBe(false);
    expect(suggestable("x".repeat(121))).toBe(false);
  });
});

describe("autocomplete: highlighting and picking", () => {
  it("marks the typed text, else the word being typed, case-insensitively", () => {
    expect(matchPieces("Q3 financial report", "FIN")).toEqual([
      { text: "Q3 ", mark: false },
      { text: "fin", mark: true },
      { text: "ancial report", mark: false },
    ]);
    expect(matchPieces("financial report", "q3 fin")).toEqual([
      { text: "fin", mark: true },
      { text: "ancial report", mark: false },
    ]);
    expect(matchPieces("Headcount", "xyz")).toEqual([{ text: "Headcount", mark: false }]);
    expect(matchPieces("Headcount", "")).toEqual([{ text: "Headcount", mark: false }]);
  });

  it("completes the word being typed, without doubling words the phrase repeats", () => {
    expect(currentWord("q3 fin")).toBe("fin");
    expect(currentWord("q3 ")).toBe("");
    expect(completePhrase("q3 fin", "financial report")).toBe("q3 financial report ");
    expect(completePhrase("show the platform road", "platform roadmap")).toBe("show the platform roadmap ");
    expect(completePhrase("gross ", "gross margin")).toBe("gross margin ");
    expect(completePhrase("", "headcount plan")).toBe("headcount plan ");
  });

  it("maps each kind to its action", () => {
    expect(applySuggestion({ kind: "query", text: "How did Q3 go?" }, "how")).toEqual({ kind: "submit", text: "How did Q3 go?" });
    expect(applySuggestion({ kind: "title", text: "Q3", doc_id: "files:a b.md" }, "q")).toEqual({ kind: "open", href: "/documents/files%3Aa%20b.md", external: false });
    expect(applySuggestion({ kind: "title", text: "Plan", doc_id: "gdrive:1", external_url: "https://docs.google.com/1" }, "p")).toEqual({
      kind: "open",
      href: "https://docs.google.com/1",
      external: true,
    });
    expect(applySuggestion({ kind: "phrase", text: "gross margin" }, "what is the gro")).toEqual({ kind: "edit", value: "what is the gross margin " });
  });
});

describe("against the mock API", () => {
  beforeAll(() => {
    const store = new Map<string, string>([["agentsearch.mock.cookie", "ask_admin_fastpath"]]);
    vi.stubGlobal("window", {
      localStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => store.set(k, v), removeItem: (k: string) => store.delete(k) },
    });
    vi.stubEnv("NEXT_PUBLIC_MOCK", "1");
    vi.resetModules();
  });

  const follow = async (api: typeof import("@/lib/api").api, runId: string) => {
    const events: RunEvent[] = [];
    await api.followRun(runId, (e) => events.push(e), new AbortController().signal);
    return events;
  };

  it("a first message creates the session and returns instant sources; the quick stream replays them, then answers", async () => {
    const { api } = await import("@/lib/api");
    const r = await api.sendFirstMessage({ message: "What was Q3 revenue?", tier: "base", sessionId: null });
    expect(r.session_id).toMatch(/^sess-/);
    expect(r.path).toBe("quick");
    expect(r.reason).toBeTruthy();
    expect(r.sources.length).toBeGreaterThan(0);
    expect(r.sources[0]).toMatchObject({ sid: "S1", title: "Q3 financial report" });
    const sess = await api.getSession(r.session_id);
    expect(sess.title).toBe("What was Q3 revenue?");

    const events = await follow(api, r.run_id);
    expect(events[0]).toMatchObject({ type: "state", data: { state: "routing", path: "quick" } });
    const replayed = events.filter((e) => e.type === "source").map((e) => e.data.sid);
    expect(replayed).toEqual(r.sources.map((s) => s.sid));
    const final = events.find((e) => e.type === "final")!;
    const out = final.data.output as { answer: string; path: string };
    expect(out.path).toBe("quick");
    expect(out.answer).toContain("[S1]");
    expect(out.answer).not.toContain("Support:");
    const deltas = events.filter((e) => e.type === "delta").map((e) => String(e.data.text)).join("");
    expect(deltas).toContain("Confidence:");

    const after = await api.getSession(r.session_id);
    expect(after.messages.at(-1)).toMatchObject({ role: "assistant", path: "quick", status: "completed" });
  }, 30_000);

  it("enumerating questions and mode research take the research path with tool calls", async () => {
    const { api } = await import("@/lib/api");
    const first = await api.sendFirstMessage({ message: "List all documents about revenue", tier: "base", sessionId: null });
    expect(first.path).toBe("research");
    const events = await follow(api, first.run_id);
    expect(routeOf(events).path).toBe("research");
    const labels = progressSteps({ events, answer: "x", done: true }).map((s) => s.label);
    expect(labels).toEqual(expect.arrayContaining(["Planning", "Listing documents: report, plan", "Writing the answer"]));
    expect(labels.some((l) => l.startsWith("Searching: "))).toBe(true);
    expect(labels.some((l) => /^Reading \d+ documents$/.test(l))).toBe(true);

    const again = await api.sendMessage(first.session_id, "What was Q3 revenue?", "base", "research");
    expect(again.path).toBe("research");
    expect(again.session_id).toBe(first.session_id);
    await api.cancelRun(again.run_id);
  }, 30_000);

  it("a question nothing matches gives a low-confidence quick answer (Research deeper is prominent)", async () => {
    const { api } = await import("@/lib/api");
    const r = await api.sendFirstMessage({ message: "zebra migration quokka", tier: "base", sessionId: null });
    expect(r.sources).toEqual([]);
    await follow(api, r.run_id);
    const m = (await api.getSession(r.session_id)).messages.at(-1)!;
    expect(isWeakAnswer(String(m.content), m.basis)).toBe(true);
  }, 30_000);

  it("suggest returns recent questions, readable titles and phrase completions", async () => {
    const { api } = await import("@/lib/api");
    const empty = await api.suggest("");
    expect(empty.suggestions.length).toBeGreaterThan(0);
    expect(empty.suggestions.every((s) => s.kind === "query")).toBe(true);
    const fin = await api.suggest("q3 fin");
    expect(fin.suggestions).toEqual(expect.arrayContaining([expect.objectContaining({ kind: "title", text: "Q3 financial report", doc_id: "files:finance/q3-report.md" })]));
    expect(fin.suggestions).toEqual(expect.arrayContaining([{ kind: "phrase", text: "financial report" }]));
    const drive = await api.suggest("onboard");
    expect(drive.suggestions.find((s) => s.kind === "title")?.external_url).toMatch(/^https:\/\/docs\.google\.com\//);
    const ctl = new AbortController();
    ctl.abort();
    await expect(api.suggest("q3", ctl.signal)).rejects.toBeDefined();
  });
});
