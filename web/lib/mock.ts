// In-browser mock of the agentsearch API, enabled with NEXT_PUBLIC_MOCK=1.
// It speaks the same HTTP shapes as the real API (incl. a real text/event-stream body), so the UI
// exercises the same client code. The first connection to each run's event stream is dropped on
// purpose mid-answer, and the resume replays a few already-seen events, to exercise resume + dedupe.

import type {
  AnswerPath,
  Basis,
  ChatSession,
  Connector,
  ConnectorManifest,
  ConnectorRun,
  Diagnostic,
  HandoffPublic,
  HandoffRow,
  Monitor,
  MonitorEvent,
  Run,
  RunError,
  RunEvent,
  SearchResult,
  Source,
  Tier,
} from "./types";
import { can } from "./admin";
import { BASE_PATH } from "./basePath";
import { ADMIN_AUDIT_ROWS, adminAuditRows, adminRoute, fakeHex, type AuditMockRow } from "./mockAdmin";
import type { Role } from "./types";

type Timed = { due: number; ev: RunEvent };
interface MockRun extends Run {
  events: Timed[];
  connections: number;
  answer: string;
  schema?: Record<string, unknown>;
  failure?: RunError;
  path?: AnswerPath;
}
interface MockSession extends ChatSession {
  runs: string[];
}

const STORE_KEY = "agentsearch.mock.v1";
const RAW_CORPUS: Omit<SearchResult, "score">[] = [
  {
    doc_id: "files:finance/q3-report.md",
    doc_version: 3,
    chunk_ids: ["files:finance/q3-report.md#3#0"],
    title: "Q3 financial report",
    uri: "file:///corpus/finance/q3-report.md",
    excerpt:
      "Quarterly revenue reached $4.2M in Q3, up 18% quarter over quarter … Gross margin held at 71% despite higher hosting costs.",
    source_updated_at: "2026-10-04T09:12:00Z",
  },
  {
    doc_id: "files:eng/platform-roadmap.md",
    doc_version: 7,
    chunk_ids: ["files:eng/platform-roadmap.md#7#2"],
    title: "Platform roadmap H2",
    uri: "file:///corpus/eng/platform-roadmap.md",
    excerpt:
      "The ingestion rewrite moves connector syncs to Temporal workflows … Search latency p95 target is 400 ms for balanced mode.",
    source_updated_at: "2026-11-20T16:40:00Z",
  },
  {
    doc_id: "files:sales/pipeline-notes.txt",
    doc_version: 1,
    chunk_ids: ["files:sales/pipeline-notes.txt#1#0"],
    title: "Sales pipeline notes",
    uri: "file:///corpus/sales/pipeline-notes.txt",
    excerpt: "Three enterprise renewals slipped from Q3 into Q4 … Expansion revenue offset most of the slip.",
    source_updated_at: "2026-09-30T11:00:00Z",
  },
  {
    doc_id: "files:people/headcount.csv",
    doc_version: 2,
    chunk_ids: ["files:people/headcount.csv#2#0"],
    title: "Headcount plan",
    uri: "file:///corpus/people/headcount.csv",
    excerpt: "Engineering 42, Sales 18, G&A 9 … Two open requisitions in platform.",
    source_updated_at: "2026-08-15T08:00:00Z",
  },
];

// Like the server: no paths in `uri`, a readable source name instead.
const CORPUS: Omit<SearchResult, "score">[] = [
  ...RAW_CORPUS.map((d) => ({
    ...d,
    uri: null,
    source_kind: "files",
    source_name: "Company files",
    label: `Files · ${d.title}`,
  })),
  {
    doc_id: "gdrive:1mockCustomerOnboarding",
    doc_version: 4,
    chunk_ids: ["gdrive:1mockCustomerOnboarding#4#0"],
    title: "Customer onboarding checklist",
    uri: null,
    excerpt: "New enterprise customers get a named onboarding lead within two business days … The revenue team owns the kickoff call.",
    source_updated_at: "2026-11-02T10:30:00Z",
    source_kind: "gdrive",
    source_name: "Shared Drive",
    label: "Drive · Customer onboarding checklist",
    external_url: "https://docs.google.com/document/d/1mockCustomerOnboarding/edit",
  },
];

const SOURCES: Source[] = CORPUS.slice(0, 3).map((d, i) => ({
  sid: `S${i + 1}`,
  doc_id: d.doc_id,
  doc_version: d.doc_version,
  chunk_ids: d.chunk_ids,
  title: d.title,
  uri: d.uri,
  excerpt: d.excerpt,
  label: d.label,
  source_name: d.source_name,
  source_kind: d.source_kind,
}));

const cite = (s: Source, excerpt: string | null = s.excerpt) => ({
  sid: s.sid,
  doc_id: s.doc_id,
  doc_version: s.doc_version,
  chunk_ids: s.chunk_ids,
  excerpt,
  title: s.title,
  label: s.label,
  source_name: s.source_name,
  source_kind: s.source_kind,
  external_url: s.external_url ?? null,
});

const toSource = (d: Omit<SearchResult, "score">, n: number): Source => ({
  sid: `S${n}`,
  doc_id: d.doc_id,
  doc_version: d.doc_version,
  chunk_ids: d.chunk_ids,
  title: d.title,
  uri: d.uri,
  excerpt: d.excerpt,
  label: d.label,
  source_name: d.source_name,
  source_kind: d.source_kind,
  external_url: d.external_url ?? null,
});

// ---------- state ----------

const runs = new Map<string, MockRun>();
interface MockState {
  sessions: MockSession[];
  monitors: Monitor[];
  spent: number;
  seeded: boolean;
  runs?: Record<string, MockRun>;
  connectors?: MockConnector[];
  connectorRuns?: Record<string, ConnectorRun[]>;
  onboardingDismissed?: boolean;
}
let state: MockState | null = null;

function load() {
  if (state) return state;
  try {
    const raw = typeof window !== "undefined" ? window.localStorage.getItem(STORE_KEY) : null;
    if (raw) state = JSON.parse(raw);
  } catch {
    /* ignore */
  }
  const seeded = seed();
  if (!state || !state.seeded) state = seeded;
  return state;
}
function save() {
  if (typeof window !== "undefined") window.localStorage.setItem(STORE_KEY, JSON.stringify(state));
}

const uid = () =>
  typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : Math.random().toString(36).slice(2);

function seed(): MockState {
  const now = Date.now();
  // A past session: first answer was redacted after an access change, second is intact.
  const r1: MockRun = {
    id: "run-seed-1",
    kind: "chat",
    tier: "base",
    status: "completed",
    input: { message: "What did the board deck say about the reorg?" },
    output: { answer: { redacted: true, reason: "access_changed" } },
    basis: {
      answer: {
        citations: [{ sid: "S1", doc_id: "files:board/deck-nov.pdf", doc_version: 2, chunk_ids: [], excerpt: null }],
        reasoning: "",
        confidence: "medium",
      },
    },
    events: [],
    connections: 1,
    answer: "",
  };
  const r2: MockRun = {
    id: "run-seed-2",
    kind: "chat",
    tier: "base",
    status: "completed",
    input: { message: "How did Q3 revenue compare with Q2?" },
    output: {
      answer:
        "Q3 revenue was $4.2M, up 18% over Q2 [S1]. Three enterprise renewals slipped into Q4, but expansion revenue offset most of it [S3].",
      path: "quick",
    },
    basis: { answer: { citations: [cite(SOURCES[0]), cite(SOURCES[2])], reasoning: "", confidence: "high" } },
    path: "quick",
    sources: SOURCES,
    events: [],
    connections: 1,
    answer: "",
  };
  runs.set(r1.id, r1);
  runs.set(r2.id, r2);
  const monId = "mon-seed-1";
  return {
    seeded: true,
    spent: 1.12,
    sessions: [
      {
        id: "sess-seed-1",
        title: "Q3 revenue review",
        active_run_id: null,
        created_at: new Date(now - 86_400_000).toISOString(),
        runs: [r1.id, r2.id],
      },
    ],
    monitors: [
      {
        id: monId,
        query: "quarterly revenue",
        webhook_url: "http://localhost:9999/hook",
        active: true,
        created_at: new Date(now - 3 * 86_400_000).toISOString(),
      },
    ],
  };
}

function persistRun(r: MockRun) {
  // Completed seeded/session runs are serialised inside the store so reloads keep them.
  const s = load();
  s.runs = s.runs ?? {};
  s.runs[r.id] = { ...r, events: [], connections: 1 };
  save();
}
function getRun(id: string): MockRun | undefined {
  return runs.get(id) ?? load().runs?.[id];
}

// ---------- run scripts ----------

function timeline(events: Omit<RunEvent, "seq">[], start: number, step = 120): Timed[] {
  return events.map((e, i) => ({
    due: start + i * step + (e.type === "delta" ? 0 : 200),
    ev: { ...e, seq: i, ts: new Date(start + i * step).toISOString() },
  }));
}

/** Cumulative timeline: each event is due `wait` ms after the previous one. */
type Paced = [Omit<RunEvent, "seq">, number];
function paced(items: Paced[], start: number): Timed[] {
  let t = start;
  return items.map(([e, wait], i) => {
    t += wait;
    return { due: t, ev: { ...e, seq: i, ts: new Date(t).toISOString() } };
  });
}
const deltas = (text: string, first: number): Paced[] =>
  (text.match(/\S+\s*/g) ?? [text]).map((t, i) => [{ type: "delta", data: { text: t } }, i === 0 ? first : 35]);
const ev = (type: string, data: Record<string, unknown>): Omit<RunEvent, "seq"> => ({ type, data });

/** Questions that ask to enumerate or aggregate go to the research loop (like the server's router). */
const RESEARCH_HINT = /\b(list|lists|all|every|each|how many|count|compare|across|enumerate|summari[sz]e)\b/i;

export interface ChatPlan {
  path: AnswerPath;
  reason: string;
  sources: Source[];
}

function routeChat(message: string, mode: unknown): Omit<ChatPlan, "sources"> {
  if (mode === "research") return { path: "research", reason: "Research requested: reading more documents." };
  if (mode === "quick") return { path: "quick", reason: "Quick answer requested." };
  if (RESEARCH_HINT.test(message)) return { path: "research", reason: "The question asks to list or aggregate across documents." };
  return { path: "quick", reason: "A direct question: answering from the top search results." };
}

/** The instant search results for a question, numbered S1..Sn: only documents that match a word of it. */
function instantSources(message: string, n = 5): Source[] {
  return search({ objective: message, mode: "fast", max_results: n })
    .results.filter((r) => r.score > 0.2)
    .map((d, i) => toSource(d, i + 1));
}

const firstSentence = (x: string) => x.split(" … ")[0].trim().replace(/\.?$/, ".");

/** Quick path: routing, the instant sources replayed, then a short cited answer with trailing Support/Confidence lines. */
function scriptQuick(message: string, plan: ChatPlan): { events: Paced[]; answer: string; sources: Source[] } {
  const top = plan.sources.slice(0, 3);
  const answer = top.length
    ? `Here is what the indexed sources say about "${message.slice(0, 60)}".\n\n` +
      top.map((s) => `- **${s.title}:** ${firstSentence(s.excerpt)} [${s.sid}]`).join("\n")
    : `I could not find anything about "${message.slice(0, 60)}" in the sources you can read.`;
  const tail = `\n\nSupport: ${top.map((s) => s.sid).join(", ") || "none"}\nConfidence: ${top.length ? "high" : "low"}`;
  return {
    answer,
    sources: plan.sources,
    events: [
      [ev("state", { state: "routing", path: plan.path, reason: plan.reason }), 0],
      ...plan.sources.map((s): Paced => [ev("source", { ...s }), 0]),
      [ev("state", { state: "running" }), 120],
      ...deltas(answer + tail, 450),
    ],
  };
}

/** Research path: the loop searches, lists, reads, then writes a longer answer citing every document. */
function scriptDeep(message: string, plan: ChatPlan): { events: Paced[]; answer: string; sources: Source[] } {
  const extra = CORPUS.filter((d) => !plan.sources.some((s) => s.doc_id === d.doc_id)).map((d, i) => toSource(d, plan.sources.length + i + 1));
  const all = [...plan.sources, ...extra];
  const sid = (title: string) => all.find((s) => s.title === title)?.sid ?? "S1";
  // Markdown like the real model writes: bold, a list with a nested list, citations inside both.
  const answer =
    `Here is what the indexed sources say about "${message.slice(0, 60)}".\n\n` +
    `**Q3 revenue was $4.2M, up 18% quarter over quarter [${sid("Q3 financial report")}].**\n\n` +
    `- **Renewals:** three enterprise renewals slipped from Q3 into Q4 [${sid("Sales pipeline notes")}].\n` +
    `  - Expansion revenue offset most of the slip [${sid("Sales pipeline notes")}].\n` +
    "  - Status: **\"Sent,\"** awaiting signature.\n" +
    `- **Platform:** the balanced-mode p95 latency target is 400 ms [${sid("Platform roadmap H2")}].\n` +
    `- **Headcount:** engineering has 42 people and two open platform requisitions [${sid("Headcount plan")}].\n` +
    `- **Onboarding:** new enterprise customers get a named onboarding lead within two business days [${sid("Customer onboarding checklist")}].`;
  const read = all.slice(0, 4);
  return {
    answer,
    sources: all,
    events: [
      [ev("state", { state: "routing", path: plan.path, reason: plan.reason }), 0],
      ...plan.sources.map((s): Paced => [ev("source", { ...s }), 0]),
      [ev("state", { state: "running" }), 150],
      [ev("progress", { step: 1, sources_considered: 0, sources_read: 0 }), 50],
      [ev("tool_call", { name: "search", input: { objective: message, queries: [], mode: "deep" } }), 600],
      [ev("tool_result", { name: "search", n_results: all.length, sources: all.map((s) => s.sid) }), 700],
      ...extra.map((s): Paced => [ev("source", { ...s }), 0]),
      [ev("progress", { step: 1, sources_considered: 14, sources_read: 0 }), 80],
      [ev("tool_call", { name: "list_documents", input: { title_terms: ["report", "plan"] } }), 450],
      [ev("tool_result", { name: "list_documents", n_results: 3 }), 500],
      [ev("progress", { step: 2, sources_considered: 18, sources_read: 0 }), 50],
      [ev("tool_call", { name: "extract", input: { doc_ids: read.map((s) => s.doc_id), objective: message } }), 400],
      [ev("tool_result", { name: "extract", n_results: read.length }), 900],
      [ev("progress", { step: 3, sources_considered: 22, sources_read: read.length }), 50],
      ...deltas(answer + `\n\nSupport: ${all.map((s) => s.sid).join(", ")}\nConfidence: high`, 500),
    ],
  };
}

function exampleValue(schema: Record<string, unknown>, path: string, basis: Basis, n: { i: number }): unknown {
  const type = schema.type;
  const conf = (["high", "medium", "low"] as const)[n.i++ % 3];
  const src = SOURCES[n.i % SOURCES.length];
  if (type === "object") {
    const props = (schema.properties ?? {}) as Record<string, Record<string, unknown>>;
    return Object.fromEntries(
      Object.entries(props).map(([k, v]) => [k, exampleValue(v, path ? `${path}.${k}` : k, basis, n)]),
    );
  }
  if (type === "array") {
    const items = (schema.items ?? { type: "string" }) as Record<string, unknown>;
    return [0, 1].map((i) => exampleValue(items, `${path}.${i}`, basis, n));
  }
  basis[path] = { citations: [cite(src)], reasoning: `Stated directly in ${src.title}.`, confidence: conf };
  if (type === "number" || type === "integer") return 42;
  if (type === "boolean") return true;
  if (Array.isArray(schema.enum)) return schema.enum[0];
  return `Value for ${path} [${src.sid}]`;
}

function scriptResearch(input: string, schema: Record<string, unknown>) {
  const basis: Basis = {};
  const output = exampleValue(schema, "", basis, { i: 0 }) as Record<string, unknown>;
  // Redact the second top-level field to show the access-changed rendering.
  const keys = Object.keys(output);
  if (keys[1]) {
    output[keys[1]] = { redacted: true, reason: "access_changed" };
    for (const k of Object.keys(basis))
      if (k === keys[1] || k.startsWith(`${keys[1]}.`))
        basis[k] = { ...basis[k], citations: basis[k].citations.map((c) => ({ ...c, excerpt: null })) };
  }
  const events: Omit<RunEvent, "seq">[] = [
    { type: "state", data: { state: "running" } },
    { type: "tool_call", data: { name: "search", input: { objective: input, queries: [], mode: "deep" } } },
    { type: "tool_result", data: { name: "search", n_results: 3 } },
    ...SOURCES.map((s) => ({ type: "source", data: { ...s } })),
    { type: "progress", data: { step: 1, sources_considered: 22, sources_read: 3 } },
    { type: "tool_call", data: { name: "extract", input: { doc_ids: SOURCES.map((s) => s.doc_id), objective: input } } },
    { type: "tool_result", data: { name: "extract", n_results: 3 } },
    { type: "progress", data: { step: 2, sources_considered: 22, sources_read: 6 } },
    { type: "state", data: { state: "finalizing" } },
    { type: "final", data: { status: "completed" } },
  ];
  return { output, basis, events };
}

/** The stored answer drops the model's trailing Support/Confidence lines (as the `final` event does). */
const stripTail = (a: string) => a.replace(/\n+\s*Support:[\s\S]*$/, "").trimEnd();

function finishChat(r: MockRun, status: "completed" | "cancelled", partial?: string) {
  const answer = stripTail(partial ?? r.answer);
  const sids = new Set([...answer.matchAll(/\[(S\d+)\]/g)].map((m) => m[1]));
  const sources = r.sources?.length ? r.sources : SOURCES;
  r.output = { answer, path: r.path ?? "quick" };
  r.basis = {
    answer: {
      citations: sources.filter((s) => sids.has(s.sid)).map((s) => cite(s)),
      reasoning: "",
      confidence: sids.size ? (r.path === "research" ? "high" : "medium") : "low",
    },
  };
  r.sources = sources;
  r.status = status;
}

function settleIfDue(r: MockRun) {
  if (r.status !== "running") return;
  const last = r.events[r.events.length - 1];
  if (!last || Date.now() < last.due) return;
  if (r.failure) {
    r.status = "failed";
    r.error = r.failure;
    r.output = null;
    r.basis = null;
  } else if (r.kind === "chat") finishChat(r, "completed");
  else r.status = "completed";
  r.finished_at = new Date().toISOString();
  const s = load();
  for (const sess of s.sessions) if (sess.active_run_id === r.id) sess.active_run_id = null;
  s.spent += 0.04;
  persistRun(r);
}

function startRun(kind: "chat" | "research", tier: Tier, input: unknown, sessionId?: string, chat?: ChatPlan): MockRun {
  const id = `run-${uid()}`;
  const now = Date.now();
  const r: MockRun = {
    id,
    kind,
    tier,
    status: "running",
    session_id: sessionId ?? null,
    input,
    output: null,
    basis: null,
    events: [],
    connections: 0,
    answer: "",
    created_at: new Date(now).toISOString(),
  };
  const failing = JSON.stringify(input).includes("[budget]");
  // Mock: `[fail:CODE]` makes a run that goes quiet and is then marked failed with CODE by the backend, without an
  // `error` event in its log (as an abandoned or timed-out run is), so the client must ask GET /v1/runs/{id}.
  const outOfBand = /\[fail:([a-z_]+)\]/.exec(JSON.stringify(input));
  if (outOfBand) {
    r.failure = { code: outOfBand[1], message: `run ${outOfBand[1]}` };
    r.events = timeline(
      [
        { type: "state", data: { state: "running" } },
        { type: "progress", data: { step: 1, sources_considered: 4, sources_read: 0 } },
      ],
      now,
      300,
    );
  } else if (failing) {
    // Mock: a run that hits the budget part-way (`[budget]` anywhere in the input).
    r.failure = {
      code: "budget_exhausted",
      message: "Budget exhausted: this run needs more than the remaining budget.",
    };
    r.events = timeline(
      [
        { type: "state", data: { state: "running" } },
        { type: "progress", data: { step: 1, sources_considered: 6, sources_read: 1 } },
        { type: "error", data: { ...r.failure } },
      ],
      now,
      300,
    );
  } else if (kind === "chat") {
    const message = (input as { message: string }).message;
    const plan = chat ?? { ...routeChat(message, "auto"), sources: instantSources(message) };
    const { events, answer, sources } = (plan.path === "research" ? scriptDeep : scriptQuick)(message, plan);
    r.answer = answer;
    r.path = plan.path;
    r.sources = sources;
    r.events = paced([...events, [ev("final", { status: "completed", output: { answer, path: plan.path } }), 80]], now);
  } else {
    const { input: text, output_schema } = input as { input: string; output_schema: Record<string, unknown> };
    const { output, basis, events } = scriptResearch(text, output_schema);
    r.output = output;
    r.basis = basis;
    r.sources = SOURCES;
    r.events = timeline(events, now, 450);
  }
  runs.set(id, r);
  return r;
}

function cancelRun(r: MockRun) {
  if (r.status !== "running") return;
  const now = Date.now();
  const kept = r.events.filter((t) => t.due <= now && t.ev.type !== "final");
  const partial = kept
    .filter((t) => t.ev.type === "delta")
    .map((t) => String(t.ev.data.text))
    .join("");
  let seq = kept.length;
  kept.push({ due: now + 50, ev: { seq: seq++, type: "state", data: { state: "cancelled" } } });
  kept.push({ due: now + 60, ev: { seq: seq++, type: "final", data: { status: "cancelled" } } });
  r.events = kept;
  if (r.kind === "chat") finishChat(r, "cancelled", partial);
  else r.status = "cancelled";
  r.finished_at = new Date().toISOString();
  const s = load();
  for (const sess of s.sessions) if (sess.active_run_id === r.id) sess.active_run_id = null;
  persistRun(r);
}

// ---------- HTTP ----------

const json = (body: unknown, status = 200) =>
  new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
const err = (status: number, code: string, message: string) => json({ error: { code, message } }, status);

const wait = (ms: number, signal?: AbortSignal | null) =>
  new Promise<void>((resolve, reject) => {
    if (signal?.aborted) return reject(new DOMException("Aborted", "AbortError"));
    const t = setTimeout(resolve, Math.max(0, ms));
    signal?.addEventListener("abort", () => {
      clearTimeout(t);
      reject(new DOMException("Aborted", "AbortError"));
    });
  });

function eventStream(r: MockRun, lastId: number | null, signal?: AbortSignal | null): Response {
  r.connections++;
  const firstConnection = r.connections === 1;
  // On resume, deliberately replay a few events the client already has; it must drop them by seq.
  let next = lastId === null ? 0 : Math.max(0, lastId - 2);
  const dropAfter = firstConnection ? Math.floor(r.events.length * 0.6) : Infinity;
  const enc = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    async start(controller) {
      try {
        controller.enqueue(enc.encode(": connected\n\n"));
        for (;;) {
          settleIfDue(r);
          const t = r.events.find((e) => e.ev.seq === next);
          if (!t) {
            if (r.status !== "running") break;
            await wait(60, signal);
            continue;
          }
          await wait(t.due - Date.now(), signal);
          if (!r.events.includes(t)) continue; // timeline changed (cancel); re-read
          const frame = `id: ${t.ev.seq}\nevent: ${t.ev.type}\ndata: ${JSON.stringify(t.ev)}\n\n`;
          // Split frames at an awkward boundary to exercise the incremental parser.
          const cut = Math.floor(frame.length / 2);
          controller.enqueue(enc.encode(frame.slice(0, cut)));
          controller.enqueue(enc.encode(frame.slice(cut)));
          next++;
          if (t.ev.type === "final") break;
          if (next >= dropAfter) {
            controller.error(new TypeError("mock: connection dropped"));
            return;
          }
        }
        controller.close();
      } catch (e) {
        try {
          controller.error(e);
        } catch {
          /* already closed */
        }
      }
    },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

function publicRun(r: MockRun): Run {
  settleIfDue(r);
  const { events: _e, connections: _c, answer: _a, schema: _s, path: _p, ...rest } = r;
  void _p;
  void _e;
  void _c;
  void _a;
  void _s;
  return rest;
}

/** Ask in a session: route the question, return the instant sources with the run (endpoints 1 and 2). */
function sendChat(sess: MockSession, body: Record<string, unknown>, budget: ReturnType<typeof mockBudget>): Response {
  if (sess.active_run_id) return err(409, "run_active", "A run is already active for this session");
  const tier = (body.tier as Tier | undefined) ?? "base";
  const poor = unaffordable(budget, tier);
  if (poor) return poor;
  const message = String(body.message ?? "");
  const plan: ChatPlan = { ...routeChat(message, body.mode), sources: instantSources(message) };
  const r = startRun("chat", tier, { message }, sess.id, plan);
  sess.runs.push(r.id);
  sess.active_run_id = r.id;
  if (!sess.title) sess.title = message.slice(0, 80);
  sess.updated_at = new Date().toISOString();
  save();
  return json({ run_id: r.id, session_id: sess.id, path: plan.path, reason: plan.reason, sources: plan.sources }, 202);
}

/** Frequent phrases of the visible titles and excerpts, for completing the word being typed. */
const PHRASES = [
  "financial report",
  "platform roadmap",
  "pipeline notes",
  "headcount plan",
  "quarterly revenue",
  "gross margin",
  "enterprise renewals",
  "expansion revenue",
  "search latency",
  "onboarding checklist",
  "open requisitions",
];

/** `GET /v1/suggest`: recent questions, readable titles and phrase completions; empty q returns recent questions. */
function suggest(q: string, limit: number, s: MockState) {
  const ql = q.trim().toLowerCase();
  const recent: string[] = [];
  const sessions = [...s.sessions].sort((a, b) => (b.updated_at ?? b.created_at).localeCompare(a.updated_at ?? a.created_at));
  for (const sess of sessions)
    for (const id of [...sess.runs].reverse()) {
      const text = String((getRun(id)?.input as { message?: string } | undefined)?.message ?? "").trim();
      if (text && !recent.includes(text) && !text.startsWith("Continue")) recent.push(text);
    }
  const queries = recent.filter((x) => !ql || (x.toLowerCase().includes(ql) && x.toLowerCase() !== ql)).slice(0, ql ? 3 : limit);
  const suggestions: { kind: string; text: string; [k: string]: unknown }[] = queries.map((text) => ({ kind: "query", text }));
  if (ql) {
    const words = ql.split(/\s+/).filter(Boolean);
    const last = /\s$/.test(q) ? "" : (words[words.length - 1] ?? "");
    for (const d of CORPUS) {
      const t = d.title.toLowerCase();
      const tw = t.split(/\W+/);
      if (t.includes(ql) || words.every((w) => tw.some((x) => x.startsWith(w)) || w.length < 3))
        if (words.some((w) => w.length >= 2 && tw.some((x) => x.startsWith(w))))
          suggestions.push({ kind: "title", text: d.title, doc_id: d.doc_id, label: d.label, source_kind: d.source_kind, external_url: d.external_url ?? null });
    }
    if (last.length >= 2)
      for (const ph of PHRASES) if (ph.startsWith(last) && ph !== last) suggestions.push({ kind: "phrase", text: ph });
  }
  return { suggestions: suggestions.slice(0, limit), took_ms: 3 };
}

function search(body: { objective: string; queries?: string[]; mode?: string; max_results?: number }) {
  const words = [body.objective, ...(body.queries ?? [])].join(" ").toLowerCase().split(/\W+/).filter(Boolean);
  const results = CORPUS.map((d) => {
    const hay = `${d.title} ${d.excerpt}`.toLowerCase();
    const hits = words.filter((w) => w.length > 2 && hay.includes(w)).length;
    return { ...d, score: Number((0.2 + hits / Math.max(1, words.length)).toFixed(3)) };
  })
    .sort((a, b) => b.score - a.score)
    .slice(0, body.max_results ?? 8);
  const mode = body.mode ?? "balanced";
  return {
    results,
    mode,
    timings_ms: { recall: 21.4, acl_check: 3.1, ...(mode !== "fast" ? { rerank: 48.9 } : {}), excerpts: 12.7, total: 88.2 },
    stats: { acl_dropped: 1, stale_dropped: mode === "deep" ? 1 : 0 },
    index_generation: "as_chunks_v1",
  };
}

// ---- tenancy / admin fixtures ----
// Sign-up magic values: invite `inv_demo` succeeds; `inv_closed` -> 403 signup_closed;
// workspace `acme` or `taken` -> 409 workspace_taken; any other invite -> 400 invalid_invite.
// Role: an API key starting with "member" is a member; every other key (incl. signup keys) is an admin.
interface MockUserRow {
  id: string;
  email: string;
  display_name: string | null;
  role: Role;
  groups: string[];
  created_at: string;
  keys: number;
}
interface MockKeyRow {
  id: string;
  label: string | null;
  prefix: string;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
}
const ago = (h: number) => new Date(Date.now() - h * 3600_000).toISOString();
const tenancy: { users: MockUserRow[]; keys: MockKeyRow[] } = {
  users: [
    { id: "5b2f9a10-0000-4000-8000-0000000a11ce", email: "alice@acme.test", display_name: "Alice", role: "admin", groups: ["eng"], created_at: ago(900), keys: 2 },
    { id: "5b2f9a10-0000-4000-8000-0000000b0b00", email: "bob@acme.test", display_name: null, role: "member", groups: ["eng", "finance"], created_at: ago(300), keys: 1 },
    { id: "5b2f9a10-0000-4000-8000-0000000ca401", email: "carol@acme.test", display_name: "Carol", role: "member", groups: [], created_at: ago(40), keys: 0 },
    { id: "5b2f9a10-0000-4000-8000-0000000da7e0", email: "dave@acme.test", display_name: "Dave", role: "security_admin", groups: ["security"], created_at: ago(200), keys: 1 },
    { id: "5b2f9a10-0000-4000-8000-0000000e1210", email: "erin@acme.test", display_name: "Erin", role: "auditor", groups: [], created_at: ago(150), keys: 1 },
    { id: "5b2f9a10-0000-4000-8000-0000000f4a2c", email: "frank@contractor.test", display_name: "Frank", role: "member", groups: ["contractors"], created_at: ago(300), keys: 1 },
  ],
  keys: [
    { id: "key-1", label: "signup", prefix: "ask_AbCdEfGh", created_at: ago(900), last_used_at: ago(1), revoked_at: null },
    { id: "key-2", label: "laptop", prefix: "ask_Zx81QwEr", created_at: ago(120), last_used_at: ago(30), revoked_at: null },
    { id: "key-3", label: "old CI", prefix: "ask_Old0Ci12", created_at: ago(2000), last_used_at: ago(900), revoked_at: ago(500) },
  ],
};
const newKey = () => `ask_${uid().replace(/-/g, "")}${uid().replace(/-/g, "").slice(0, 8)}`;

function tenancyRoute(method: string, p: string, body: Record<string, unknown>, isAdmin: boolean): Response | null {
  if (p === "/v1/keys" && method === "GET") return json(tenancy.keys);
  if (p === "/v1/keys" && method === "POST") {
    const api_key = newKey();
    const row: MockKeyRow = { id: `key-${uid()}`, label: (body.label as string) || null, prefix: api_key.slice(0, 12), created_at: new Date().toISOString(), last_used_at: null, revoked_at: null };
    tenancy.keys.unshift(row);
    return json({ id: row.id, api_key, prefix: row.prefix }, 201);
  }
  let m = p.match(/^\/v1\/keys\/([^/]+)$/);
  if (m && method === "DELETE") {
    const k = tenancy.keys.find((x) => x.id === m![1]) ?? services.flatMap((x) => x.key_list).find((x) => x.id === m![1]);
    if (!k) return err(404, "not_found", "key not found");
    k.revoked_at = k.revoked_at ?? new Date().toISOString();
    return new Response(null, { status: 204 });
  }
  if (p.startsWith("/v1/tenant") && !isAdmin) return err(403, "forbidden", "Admin role required");
  if (p === "/v1/tenant" && method === "GET")
    return json({
      tenant_id: "7d1c3c0e-0000-4000-8000-00000000acme",
      workspace: "acme",
      status: "active",
      monthly_budget_usd: null,
      effective_budget_usd: 50,
      period: "2026-12",
      spent_usd: 12.4,
      reserved_usd: 0.25,
    });
  if (p === "/v1/tenant/users" && method === "GET") return json(tenancy.users);
  if (p === "/v1/tenant/users" && method === "POST") {
    const email = String(body.email ?? "").toLowerCase();
    if (!email) return err(422, "validation_error", "email is required");
    if (tenancy.users.some((u) => u.email === email)) return err(409, "user_exists", `${email} is already a member`);
    const u: MockUserRow = { id: `user-${uid()}`, email, display_name: null, role: (["admin", "member", "security_admin", "auditor"] as Role[]).find((r) => r === body.role) ?? "member", groups: (body.groups as string[]) ?? [], created_at: new Date().toISOString(), keys: 1 };
    tenancy.users.push(u);
    return json({ user_id: u.id, api_key: newKey() }, 201);
  }
  m = p.match(/^\/v1\/tenant\/users\/([^/]+)$/);
  if (m) {
    const u = tenancy.users.find((x) => x.id === m![1]);
    if (!u) return err(404, "not_found", "user not found");
    const lastAdmin = u.role === "admin" && tenancy.users.filter((x) => x.role === "admin").length === 1;
    if (method === "PATCH") {
      if (body.role && body.role !== "admin" && lastAdmin) return err(409, "last_admin", "A workspace needs at least one admin");
      if (body.role) u.role = body.role as Role;
      if (body.groups) u.groups = body.groups as string[];
      return json(u);
    }
    if (method === "DELETE") {
      if (lastAdmin) return err(409, "last_admin", "A workspace needs at least one admin");
      tenancy.users = tenancy.users.filter((x) => x !== u);
      return new Response(null, { status: 204 });
    }
  }
  return null;
}


// ---- audit + service accounts (contract items 7 and 9) ----
// Keys: "svc_<scope>[_<scope>]" is a service account (scopes after "svc_", "svc_all" = "*"; never admin).
// A key containing "empty" sees an empty audit list. Audit pages hold 20 rows; cursor = offset.
const AUDIT_PAGE = 20;
const AUDIT_ACTIONS_MOCK = ["search", "search", "chat", "research", "extract", "run_read", "monitor_match"];
const AUDIT_QUERIES = ["Q3 revenue growth", "roadmap latency target", "renewals slipped", "headcount plan", null, "board deck reorg", "gross margin, hosting"];
function auditAll(): AuditMockRow[] {
  const rows = Array.from({ length: 55 - ADMIN_AUDIT_ROWS }, (_, i) => {
    const u = tenancy.users[i % tenancy.users.length];
    const action = AUDIT_ACTIONS_MOCK[i % AUDIT_ACTIONS_MOCK.length];
    const nDocs = (i * 7) % 4;
    const docs = Array.from({ length: nDocs }, (_, j) => CORPUS[(i + j) % CORPUS.length]).map((d) => ({ doc_id: d.doc_id, title: d.title }));
    return {
      id: `aud-${String(i).padStart(3, "0")}`,
      at: new Date(Date.parse("2026-12-12T18:00:00Z") - i * 5.3 * 3600_000).toISOString(),
      user_id: u.id,
      user_email: u.email,
      actor_kind: "human",
      action,
      query: action === "run_read" || action === "monitor_match" ? null : AUDIT_QUERIES[i % AUDIT_QUERIES.length],
      run_id: action === "chat" || action === "research" || action === "run_read" ? `run-${i}` : null,
      docs,
      denied_count: i % 5 === 0 ? (i % 3) + 1 : 0,
    };
  });
  // SSO sign-ins (contract item 8): no query or documents; actor_label is the display-name snapshot.
  const signIns = [0, 1].map((j) => {
    const u = tenancy.users[j];
    return {
      id: `aud-sso-${j}`,
      at: new Date(Date.parse("2026-12-12T18:30:00Z") - j * 26 * 3600_000).toISOString(),
      user_id: u.id,
      user_email: u.email,
      actor_label: u.display_name,
      actor_kind: "human",
      action: "sign_in",
      query: null,
      run_id: null,
      docs: [],
      denied_count: 0,
    };
  });
  const all = ([...signIns, ...rows, ...adminAuditRows(tenancy.users)] as AuditMockRow[]).sort((a, b) => b.at.localeCompare(a.at));
  return all.map((r, i) => ({ ...r, seq: all.length - i, entry_hash: fakeHex(`${r.id}:${all.length - i}`) }));
}
function auditFiltered(url: URL, empty: boolean): AuditMockRow[] {
  if (empty) return [];
  const q = url.searchParams;
  const since = q.get("since") ? Date.parse(q.get("since")!) : -Infinity;
  const until = q.get("until") ? Date.parse(q.get("until")!) : Infinity;
  return auditAll().filter(
    (r) =>
      (!q.get("user_id") || r.user_id === q.get("user_id")) &&
      (!q.get("doc_id") || r.docs.some((d) => d.doc_id === q.get("doc_id"))) &&
      (!q.get("action") || r.action === q.get("action")) &&
      (!q.get("actor") || `${r.user_email ?? ""} ${r.actor_label ?? ""}`.toLowerCase().includes(q.get("actor")!.toLowerCase())) &&
      Date.parse(r.at) >= since &&
      Date.parse(r.at) < until,
  );
}
const csvCell = (v: unknown) => {
  const s = v === null || v === undefined ? "" : String(v);
  return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
};

interface MockSvc {
  id: string;
  name: string;
  email: string;
  groups: string[];
  scopes: string[];
  monthly_budget_usd: number | null;
  spent_usd: number;
  last_used_at: string | null;
  created_at: string;
  key_list: MockKeyRow[];
}
const svcKey = (label: string, hoursAgo: number, used: number | null, revoked = false): MockKeyRow => ({
  id: `skey-${uid()}`, label, prefix: newKey().slice(0, 12), created_at: ago(hoursAgo), last_used_at: used === null ? null : ago(used), revoked_at: revoked ? ago(1) : null,
});
const services: MockSvc[] = [
  { id: "svc-0001", name: "ci-indexer", email: "ci-indexer@service.acme", groups: ["eng"], scopes: ["search", "extract"], monthly_budget_usd: 5, spent_usd: 3.72, last_used_at: ago(2), created_at: ago(500), key_list: [svcKey("key 1", 500, 2)] },
  { id: "svc-0002", name: "slack-bot", email: "slack-bot@service.acme", groups: ["eng", "finance"], scopes: ["chat", "search", "monitors"], monthly_budget_usd: null, spent_usd: 0.4, last_used_at: null, created_at: ago(60), key_list: [svcKey("key 1", 60, null), svcKey("key 2", 10, null)] },
];
const svcView = ({ key_list, spent_usd, ...x }: MockSvc) => ({ ...x, spent_usd_this_month: spent_usd, keys: key_list });

function auditServiceRoute(method: string, p: string, url: URL, body: Record<string, unknown>, empty: boolean): Response | null {
  if (p === "/v1/tenant/audit" && method === "GET") {
    const all = auditFiltered(url, empty);
    const off = Number(url.searchParams.get("cursor") ?? 0) || 0;
    const rows = all.slice(off, off + AUDIT_PAGE);
    return json({ rows, next_cursor: off + AUDIT_PAGE < all.length ? String(off + AUDIT_PAGE) : null });
  }
  if (p === "/v1/tenant/audit.csv" && method === "GET") {
    const head = "at,user,action,query,documents,denied_count";
    const lines = auditFiltered(url, empty).map((r) =>
      [r.at, r.user_email, r.action, r.query, r.docs.map((d) => d.title).join("; "), r.denied_count].map(csvCell).join(","),
    );
    return new Response([head, ...lines].join("\n") + "\n", { status: 200, headers: { "Content-Type": "text/csv" } });
  }
  if (p === "/v1/tenant/service-accounts" && method === "GET") return json({ service_accounts: services.map(svcView) });
  if (p === "/v1/tenant/service-accounts" && method === "POST") {
    const name = String(body.name ?? "").trim().toLowerCase();
    const scopes = (body.scopes as string[]) ?? [];
    if (!/^[a-z0-9][a-z0-9-]*$/.test(name)) return err(422, "validation_error", "name must be lowercase letters, digits and dashes");
    if (!scopes.length) return err(422, "validation_error", "at least one scope is required");
    if (services.some((x) => x.name === name)) return err(409, "user_exists", `${name} already exists`);
    const key = newKey();
    const k = svcKey("key 1", 0, null);
    const svc: MockSvc = { id: `svc-${uid()}`, name, email: `${name}@service.acme`, groups: (body.groups as string[]) ?? [], scopes, monthly_budget_usd: (body.monthly_budget_usd as number | null) ?? null, spent_usd: 0, last_used_at: null, created_at: new Date().toISOString(), key_list: [{ ...k, prefix: key.slice(0, 12) }] };
    services.push(svc);
    return json({ user_id: svc.id, api_key: key }, 201);
  }
  const m = p.match(/^\/v1\/tenant\/service-accounts\/([^/]+)(?:\/keys(?:\/([^/]+))?)?$/);
  if (m) {
    const svc = services.find((x) => x.id === m[1]);
    if (!svc) return err(404, "not_found", "service account not found");
    const isKeys = p.includes("/keys");
    if (!isKeys && method === "PATCH") {
      if (body.groups) svc.groups = body.groups as string[];
      if (body.scopes) {
        if (!(body.scopes as string[]).length) return err(422, "validation_error", "at least one scope is required");
        svc.scopes = body.scopes as string[];
      }
      if ("monthly_budget_usd" in body) svc.monthly_budget_usd = (body.monthly_budget_usd as number | null) ?? null;
      return json(svcView(svc));
    }
    if (!isKeys && method === "DELETE") {
      services.splice(services.indexOf(svc), 1);
      return new Response(null, { status: 204 });
    }
    if (isKeys && !m[2] && method === "GET") return json({ keys: svc.key_list });
    if (isKeys && !m[2] && method === "POST") {
      const api_key = newKey();
      const row = { ...svcKey(`key ${svc.key_list.length + 1}`, 0, null), prefix: api_key.slice(0, 12) };
      svc.key_list.push(row);
      return json({ id: row.id, api_key, prefix: row.prefix }, 201);
    }
    if (isKeys && m[2] && method === "DELETE") {
      const k = svc.key_list.find((x) => x.id === m[2]);
      if (!k) return err(404, "not_found", "key not found");
      k.revoked_at = k.revoked_at ?? new Date().toISOString();
      return new Response(null, { status: 204 });
    }
  }
  return null;
}

/** Scope each route family needs (contract item 9); `null` = no scope check. */
function requiredScope(p: string): string | null {
  if (p.startsWith("/v1/search") || p.startsWith("/v1/extract")) return p.startsWith("/v1/search") ? "search" : "extract";
  if (p.startsWith("/v1/chat")) return "chat";
  if (p.startsWith("/v1/research")) return "research";
  if (p.startsWith("/v1/monitors")) return "monitors";
  if (p.startsWith("/v1/connectors")) return "connectors:read";
  return null;
}
const svcScopes = (bearer: string) => (bearer.startsWith("svc_all") ? ["*"] : bearer.replace(/^svc_/, "").split("_").filter(Boolean));

// ---------- budget (contract item 3) ----------

const TIER_MAX_COST: Record<Tier, number> = { lite: 0.05, base: 0.25, core: 1, pro: 3 };

/** Mock budgets: workspace $10/month. An API key containing "low" has $0.30 left (only lite/base affordable). */
function mockBudget(spent: number, low: boolean) {
  const limit = 10;
  const spentUsd = low ? 9.7 : Number((2.6 + spent).toFixed(2));
  const reserved = 0;
  const remaining = Number((limit - spentUsd - reserved).toFixed(2));
  const effective = { scope: "tenant", limit_usd: limit, spent_usd: spentUsd, reserved_usd: reserved, remaining_usd: remaining };
  const affordable = (Object.keys(TIER_MAX_COST) as Tier[]).filter((t) => TIER_MAX_COST[t] <= remaining);
  return {
    remaining,
    body: {
      budgets: [
        { scope: "user:5b2f9a10", period: "2026-12", limit_usd: null, reserved_usd: 0, spent_usd: Number(spent.toFixed(2)) },
        { scope: "tenant", period: "2026-12", limit_usd: limit, reserved_usd: reserved, spent_usd: spentUsd },
      ],
      effective,
      affordable_tiers: affordable,
    },
  };
}

function unaffordable(b: ReturnType<typeof mockBudget>, tier: Tier): Response | null {
  const need = TIER_MAX_COST[tier] ?? 0.25;
  if (need <= b.remaining) return null;
  return json(
    {
      error: {
        code: "budget_exhausted",
        message: "The budget cannot cover this run",
        details: { scope: "tenant", remaining_usd: b.remaining, required_usd: need },
      },
    },
    402,
  );
}

// ---------- connectors (contract item 5) ----------

type MockConnector = Connector;
const DEFAULT_ROOT = "/srv/agentsearch/sources/acme";
const APPROVED_ROOTS = [DEFAULT_ROOT, "/Users/demo/agentsearch-docs"];
const isoAgo = (min: number) => new Date(Date.now() - min * 60_000).toISOString();

function seedConnectors(): { list: MockConnector[]; runs: Record<string, ConnectorRun[]> } {
  const run = (id: string, min: number, over: Partial<ConnectorRun> = {}): ConnectorRun => ({
    id,
    status: "completed",
    started_at: isoAgo(min + 1),
    finished_at: isoAgo(min),
    docs_upserted: 14,
    docs_deleted: 1,
    docs_skipped: 0,
    docs_unchanged: 0,
    skip_reasons: {},
    errors: 0,
    error: null,
    ...over,
  });
  const list: MockConnector[] = [
    {
      id: "conn-files",
      kind: "files",
      name: "Team docs",
      config: { root: DEFAULT_ROOT },
      schedule_cron: "*/15 * * * *",
      status: "active",
      documents: CORPUS.length - Math.floor(CORPUS.length / 3),
      created_at: isoAgo(60 * 24 * 9),
    },
    {
      id: "conn-drive",
      kind: "gdrive",
      name: "Finance drive",
      config: { service_account_json: "***", impersonate: "svc@acme.test", drive_id: "0AFinance" },
      schedule_cron: "0 3 * * *",
      status: "active",
      documents: Math.floor(CORPUS.length / 3),
      created_at: isoAgo(60 * 24 * 4),
    },
    {
      id: "conn-drive-oauth",
      kind: "gdrive",
      name: "Sales drive",
      config: { oauth: "***", account_email: "dana@acme.test" },
      schedule_cron: "0 * * * *",
      status: "needs_reauth",
      paused: true,
      documents: 0,
      created_at: isoAgo(60 * 24 * 12),
    },
    {
      id: "conn-old",
      kind: "files",
      name: "Legacy share",
      config: { root: "/mnt/legacy" },
      schedule_cron: "",
      status: "active",
      documents: 0,
      created_at: isoAgo(60 * 24 * 30),
    },
  ];
  const runs: Record<string, ConnectorRun[]> = {
    "conn-files": [run("sr-1", 6)],
    "conn-drive": [run("sr-2", 60 * 5, { errors: 2, docs_upserted: 3, docs_deleted: 0, docs_skipped: 4, docs_unchanged: 20, skip_reasons: { no_text: 1, too_large: 1, unsupported: 1, export_refused: 1 }, status: "failed", error: "Drive API 403: rate limit exceeded" })],
    "conn-drive-oauth": [run("sr-4", 60 * 26, { status: "failed", docs_upserted: 0, docs_deleted: 0, errors: 1, error: "Google access was revoked (invalid_grant)" })],
    "conn-old": [run("sr-3", 60 * 3, { status: "failed", docs_upserted: 0, docs_deleted: 0, errors: 1, error: "root_not_allowed" })],
  };
  return { list, runs };
}

const DRIVE_SKIPPED = [
  { source_id: "gd-1", title: "Scanned invoice - March.pdf", reason: "no_text", detail: null, uri: "https://drive.example.test/file/gd-1", content_type: "application/pdf", minAgo: 300 },
  { source_id: "gd-2", title: "Board meeting recording.mp4", reason: "too_large", detail: "1.8 GB; the limit is 50 MB", uri: "https://drive.example.test/file/gd-2", content_type: "video/mp4", minAgo: 300 },
  { source_id: "gd-3", title: "Export-2024.zip", reason: "unsupported", detail: null, uri: "https://drive.example.test/file/gd-3", content_type: "application/zip", minAgo: 300 },
  { source_id: "gd-4", title: "Q3 forecast (shared model)", reason: "export_refused", detail: "The owner disabled downloads", uri: null, content_type: "application/vnd.google-apps.spreadsheet", minAgo: 300 },
];

function nextRun(cron: string | null, paused: boolean | undefined): string | null {
  if (!cron || paused) return null;
  const every = cron.match(/^\*\/(\d+) \* \* \* \*$/);
  if (every) return new Date(Date.now() + (Number(every[1]) - (Math.floor(Date.now() / 60_000) % Number(every[1]))) * 60_000).toISOString();
  return new Date(Date.now() + 3 * 3600_000).toISOString();
}

// ---------- connect framework ----------
// Handoffs and Google's authorization of client IDs live under their own storage key and are re-read on every
// call, so the public handoff page in another tab and the Connectors page see each other's changes.

const DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"];
const GDRIVE_KEY_STEPS = [
  { text: "Create or pick a Google Cloud project.", url: "https://console.cloud.google.com/projectcreate" },
  {
    text: "Turn on the Google Drive API (and the Admin SDK, used later for group sync).",
    url: "https://console.cloud.google.com/flows/enableapi?apiid=drive.googleapis.com,admin.googleapis.com",
  },
  { text: "Create a service account. It needs no roles.", url: "https://console.cloud.google.com/iam-admin/serviceaccounts/create" },
  {
    text: "Open the service account, go to the Keys tab, choose Add key, Create new key, JSON. The file downloads; choose it here.",
  },
  {
    text: "If Google says key creation is disabled by an organization policy (iam.disableServiceAccountKeyCreation), use Sign in with Google instead, or ask your Google Cloud admin.",
  },
];
const DWD_URL = "https://admin.google.com/ac/owl/domainwidedelegation";
const DWD_STEPS = [
  { text: "Sign in as a Google Workspace super admin and open Domain-wide delegation. Click Add new.", url: DWD_URL },
  { text: "Paste this Client ID.", copy: "{service_account_json.client_id}" },
  { text: "Paste these OAuth scopes.", copy: "{@scopes}" },
  { text: "Click Authorize. Changes can take a few minutes, occasionally up to 24 hours." },
];

export const MOCK_MANIFESTS: ConnectorManifest[] = [
  {
    kind: "gdrive",
    title: "Google Drive",
    summary: "Docs, Sheets, Slides and files, with their sharing permissions.",
    methods: [
      {
        id: "oauth",
        label: "Sign in with Google",
        recommended: true,
        provider: "google",
        scopes: [...DRIVE_SCOPES, "openid", "email"],
        description: "Index the files your Google account can see. One click if you are already signed in to Google.",
        coverage: "Files your account can open",
      },
      {
        id: "credentials",
        label: "Service account key",
        recommended: false,
        scopes: DRIVE_SCOPES,
        description: "For admins who manage their own Google Cloud project. Indexes the whole organization.",
        coverage: "Everything in your Google Workspace",
        fields: [
          {
            key: "service_account_json",
            label: "Service account key file",
            type: "file",
            required: true,
            accept: ".json,application/json",
            parse: "json",
            expect: { type: "service_account", has: ["client_email", "private_key", "project_id", "client_id"] },
            how_to_get: {
              summary: "A JSON key file for a service account in your Google Cloud project. About 5 minutes.",
              steps: GDRIVE_KEY_STEPS,
              docs_url: "https://cloud.google.com/iam/docs/keys-create-delete",
            },
          },
          {
            key: "impersonate",
            label: "Act as user",
            type: "email",
            required: true,
            placeholder: "admin@yourcompany.com",
            help: "An admin or any user in your domain; the key acts as this user to list the organization's files.",
          },
          {
            key: "drive_id",
            label: "Shared drive ID (optional)",
            type: "text",
            required: false,
            placeholder: "0AbCdEfGhIjKlUk9PVA",
            help: "Leave empty to index everything the user can see. The ID is the last part of the shared drive's address.",
          },
        ],
        next_steps: [
          {
            text: "Turn on the Drive API for {service_account_json.project_id}.",
            url: "https://console.cloud.google.com/apis/library/drive.googleapis.com?project={service_account_json.project_id}",
          },
          ...DWD_STEPS,
        ],
        handoff: {
          label: "Ask your Google Workspace admin to authorize the key",
          steps: DWD_STEPS,
          values: ["service_account_json.client_id", "@scopes"],
        },
      },
    ],
    checks: [
      { id: "key_format", label: "Key file is a service account key" },
      { id: "token", label: "Google authorized the key" },
      { id: "drive_api", label: "Drive API is on" },
      { id: "shared_drive", label: "Shared drive is reachable" },
    ],
  },
  {
    kind: "files",
    title: "Files on the server",
    summary: "A folder on the machine that runs agentsearch, approved by your operator.",
    methods: [
      {
        id: "folder",
        label: "Server folder",
        recommended: true,
        description: "Index a folder your operator approved. Nothing to sign in to.",
        coverage: "Everything in that folder",
        fields: [
          {
            key: "root",
            label: "Folder path",
            type: "text",
            required: true,
            placeholder: DEFAULT_ROOT,
            help: "Must be under a folder your operator approved.",
          },
        ],
      },
    ],
    checks: [{ id: "root_allowed", label: "Folder is approved" }],
  },
];

interface MockHandoff extends HandoffRow {
  token: string;
  values: Record<string, string>;
  requester_email: string;
}
interface ConnectStore {
  handoffs: MockHandoff[];
  /** client_id → when Google finishes authorizing it (ms). */
  authorized: Record<string, number>;
}
const CONNECT_KEY = "agentsearch.mock.connect.v1";
let connectMem: ConnectStore = { handoffs: [], authorized: {} };
function connectLoad(): ConnectStore {
  try {
    const raw = typeof window !== "undefined" ? window.localStorage.getItem(CONNECT_KEY) : null;
    if (raw) connectMem = JSON.parse(raw);
  } catch {
    /* ignore */
  }
  return connectMem;
}
function connectSave(c: ConnectStore) {
  connectMem = c;
  if (typeof window !== "undefined") window.localStorage.setItem(CONNECT_KEY, JSON.stringify(c));
}
const webUrl = () => (typeof window !== "undefined" && window.location?.origin ? window.location.origin : "http://localhost:3000") + BASE_PATH;
/** Google "propagates" a new delegation after this long in the mock (a completed handoff is immediate). */
const MOCK_PROPAGATION_MS = 20_000;

function diagnose(kind: string, method: string, config: Record<string, unknown>, stored?: MockConnector): Diagnostic[] {
  const manifest = MOCK_MANIFESTS.find((m) => m.kind === kind);
  const out: Diagnostic[] = [];
  let stopped = false;
  const add = (id: string, run: () => Omit<Diagnostic, "id" | "label"> | null) => {
    const label = manifest?.checks.find((c) => c.id === id)?.label ?? id;
    if (stopped) return out.push({ id, label, status: "skipped", message: "Skipped until the check above passes." });
    const r = run();
    if (!r) return;
    out.push({ id, label, ...r });
    if (r.status === "fail" || r.status === "pending") stopped = true;
  };
  if (kind === "files") {
    const root = String(config.root ?? "");
    add("root_allowed", () =>
      APPROVED_ROOTS.some((a) => root === a || root.startsWith(`${a}/`))
        ? { status: "ok", message: `${root} is under an approved folder.` }
        : { status: "fail", message: `${root || "(empty)"} is not under a folder your operator approved. Your workspace folder is ${DEFAULT_ROOT}.` },
    );
    return out;
  }
  if (method === "oauth") {
    const label = (id: string) => (id === "token" ? "Google access works" : (manifest?.checks.find((c) => c.id === id)?.label ?? id));
    const revoked = stored?.status === "needs_reauth";
    out.push(
      revoked
        ? { id: "token", label: label("token"), status: "fail", message: "Access was revoked; reconnect." }
        : { id: "token", label: label("token"), status: "ok", message: `Signed in as ${String(stored?.config.account_email ?? "your account")}.` },
    );
    out.push(
      revoked
        ? { id: "drive_api", label: label("drive_api"), status: "skipped", message: "Skipped until the check above passes." }
        : { id: "drive_api", label: label("drive_api"), status: "ok", message: "Drive answered." },
    );
    return out;
  }
  // gdrive credentials
  if (stored && config.service_account_json === "***") {
    for (const c of manifest?.checks ?? [])
      out.push({ id: c.id, label: c.label, status: c.id === "shared_drive" && !config.drive_id ? "skipped" : "ok", message: c.id === "shared_drive" && !config.drive_id ? "No shared drive set." : "OK" });
    return out;
  }
  const key = config.service_account_json as Record<string, string> | undefined;
  const imp = String(config.impersonate ?? "");
  const keyFix = { label: "How to create a key", url: "https://console.cloud.google.com/iam-admin/serviceaccounts" };
  add("key_format", () =>
    key && typeof key === "object" && key.type === "service_account" && key.client_email && key.private_key && key.project_id && key.client_id
      ? { status: "ok", message: `Key for ${key.client_email}.` }
      : { status: "fail", message: "This is not a service account key file.", fix: keyFix },
  );
  add("token", () => {
    if (/^nobody@/i.test(imp)) return { status: "fail", message: `${imp} is not a user in your Google Workspace.` };
    if (/disabled/i.test(key?.private_key_id ?? "")) return { status: "fail", message: "This key was deleted or disabled; create a new one.", fix: keyFix };
    const store = connectLoad();
    const at = store.authorized[key!.client_id];
    if (at === undefined) {
      store.authorized[key!.client_id] = Date.now() + MOCK_PROPAGATION_MS;
      connectSave(store);
    }
    if (at !== undefined && at <= Date.now()) return { status: "ok", message: `Signed in to Google as ${imp}.` };
    return {
      status: "pending",
      message: `Google has not authorized client ID ${key!.client_id} for these scopes yet. A Workspace super admin adds it under domain-wide delegation; changes can take up to 24 hours.`,
      fix: { label: "Open domain-wide delegation", url: DWD_URL },
    };
  });
  add("drive_api", () =>
    /off/.test(key?.project_id ?? "")
      ? {
          status: "fail",
          message: `The Drive API is off for project ${key!.project_id}.`,
          fix: { label: "Turn on the Drive API", url: `https://console.cloud.google.com/apis/library/drive.googleapis.com?project=${encodeURIComponent(key!.project_id)}` },
        }
      : { status: "ok", message: "Drive answered." },
  );
  add("shared_drive", () =>
    !config.drive_id
      ? { status: "skipped", message: "No shared drive set: everything the user can see is indexed." }
      : /missing/i.test(String(config.drive_id))
        ? { status: "fail", message: `Shared drive not found, or ${imp} is not a member.` }
        : { status: "ok", message: "Shared drive found." },
  );
  return out;
}
const diagOk = (d: Diagnostic[]) => d.every((x) => x.status === "ok" || x.status === "skipped");

function handoffPublic(h: MockHandoff): HandoffPublic {
  const manifest = MOCK_MANIFESTS.find((m) => m.kind === h.kind);
  const method = manifest?.methods.find((m) => m.id === h.method);
  return {
    tenant_display: "Acme",
    requester_email: h.requester_email,
    kind_title: manifest?.title ?? h.kind,
    method_label: method?.label ?? h.method,
    steps: method?.handoff?.steps ?? [],
    values: h.values,
    note: h.note ?? null,
    status: h.status !== "done" && Date.parse(h.expires_at) < Date.now() ? "expired" : h.status,
    created_at: h.created_at,
  };
}

/** `GET /v1/handoffs/{token}` and `POST …/complete`: no auth, the token is the capability. */
function publicHandoffRoute(method: string, p: string, body: Record<string, unknown>): Response | null {
  const m = p.match(/^\/v1\/handoffs\/([^/]+)(\/complete)?$/);
  if (!m) return null;
  const store = connectLoad();
  const token = decodeURIComponent(m[1]);
  if (token === "hof_expired_demo")
    return json(handoffPublic({ ...demoHandoff(token), created_at: isoAgo(60 * 24 * 15), expires_at: isoAgo(60 * 24) }));
  const h = store.handoffs.find((x) => x.token === token);
  if (!h) return err(404, "not_found", "This link is not valid");
  if (m[2] && method === "POST") {
    if (handoffPublic(h).status === "expired") return err(410, "handoff_expired", "This link has expired");
    h.status = "done";
    h.completed_at = new Date().toISOString();
    if (typeof body.note === "string" && body.note.trim()) h.completion_note = body.note.trim();
    const cid = h.values["service_account_json.client_id"];
    if (cid) store.authorized[cid] = Date.now();
    connectSave(store);
    return json(handoffPublic(h));
  }
  if (!m[2] && method === "GET") return json(handoffPublic(h));
  return null;
}
const demoHandoff = (token: string): MockHandoff => ({
  id: `hof-${token}`,
  token,
  kind: "gdrive",
  method: "credentials",
  status: "open",
  values: { "service_account_json.client_id": "104857392016482039571", "@scopes": DRIVE_SCOPES.join(",") },
  requester_email: "dana@acme.test",
  created_at: new Date().toISOString(),
  expires_at: new Date(Date.now() + 14 * 86400_000).toISOString(),
});

/** The new admin endpoints under /v1/connectors; null when the path is not one of them. */
function connectRoute(
  method: string,
  p: string,
  body: Record<string, unknown>,
  isAdmin: boolean,
  bearer: string,
  s: { connectors: MockConnector[]; connectorRuns: Record<string, ConnectorRun[]> },
): Response | null {
  const adminOnly = () => (isAdmin ? null : err(403, "forbidden", "Admin role required"));
  if (p === "/v1/connectors/kinds" && method === "GET") {
    const off = bearer.includes("nooauth");
    return json({
      kinds: MOCK_MANIFESTS.map((k) => ({
        ...k,
        methods: k.methods.map((m) => (m.id === "oauth" ? { ...m, available: !off, ...(off ? { unavailable_reason: "operator_not_configured" } : {}) } : m)),
      })),
    });
  }
  if (p === "/v1/connectors/diagnose" && method === "POST") {
    const denied = adminOnly();
    if (denied) return denied;
    const d = diagnose(String(body.kind), String(body.method), (body.config as Record<string, unknown>) ?? {});
    return json({ ok: diagOk(d), diagnostics: d });
  }
  const dm = p.match(/^\/v1\/connectors\/([^/]+)\/diagnose$/);
  if (dm && method === "POST") {
    const denied = adminOnly();
    if (denied) return denied;
    const c = s.connectors.find((x) => x.id === dm[1]);
    if (!c) return err(404, "not_found", "connector not found");
    const d = diagnose(c.kind, "oauth" in c.config ? "oauth" : "credentials", c.config, c);
    return json({ ok: diagOk(d), diagnostics: d });
  }
  if (p === "/v1/connectors/oauth/start" && method === "POST") {
    const denied = adminOnly();
    if (denied) return denied;
    if (bearer.includes("nooauth")) return err(409, "provider_not_configured", "Google sign-in is not set up on this deployment");
    const name = String(body.name ?? "").trim();
    // Simulates the provider round trip: the real flow lands on /v1/connectors/oauth/callback, which redirects here.
    if (/deny|cancel/i.test(name)) return json({ authorize_url: `${webUrl()}/connectors?connect_error=access_denied` });
    if (typeof body.connector_id === "string") {
      const c = s.connectors.find((x) => x.id === body.connector_id);
      if (!c) return err(404, "not_found", "connector not found");
      c.status = "active";
      c.paused = false;
      save();
      return json({ authorize_url: `${webUrl()}/connectors?connected=${c.id}` });
    }
    if (!name) return err(422, "validation_error", "name is required");
    const c: MockConnector = {
      id: `conn-${uid()}`,
      kind: String(body.kind ?? "gdrive"),
      name,
      config: { oauth: "***", account_email: "you@acme.test" },
      schedule_cron: body.schedule_cron === undefined ? "*/15 * * * *" : String(body.schedule_cron),
      status: "active",
      created_at: new Date().toISOString(),
    };
    s.connectors.push(c);
    s.connectorRuns[c.id] = [
      { id: `sr-${uid()}`, status: "running", started_at: new Date().toISOString(), finished_at: null, docs_upserted: 0, docs_deleted: 0, errors: 0, error: null },
    ];
    save();
    return json({ authorize_url: `${webUrl()}/connectors?connected=${c.id}` });
  }
  if (p === "/v1/connectors/handoffs") {
    const denied = adminOnly();
    if (denied) return denied;
    const store = connectLoad();
    if (method === "GET")
      return json({
        handoffs: [...store.handoffs]
          .sort((a, b) => b.created_at.localeCompare(a.created_at))
          .map(({ token: _t, values: _v, requester_email: _r, ...row }) => ({ ...row, status: handoffPublic({ token: _t, values: _v, requester_email: _r, ...row }).status })),
      });
    if (method === "POST") {
      const manifest = MOCK_MANIFESTS.find((m) => m.kind === body.kind);
      const meth = manifest?.methods.find((m) => m.id === body.method);
      if (!meth?.handoff) return err(422, "validation_error", "This method has no handoff");
      const values = (body.values as Record<string, string>) ?? {};
      const bad = Object.keys(values).find((k) => !meth.handoff!.values.includes(k));
      if (bad) return err(422, "value_not_allowed", `${bad} cannot be shared in a handoff`);
      const token = `hof_${uid().replace(/-/g, "")}`;
      const h: MockHandoff = {
        id: `hof-${uid()}`,
        token,
        kind: String(body.kind),
        method: String(body.method),
        connector_id: typeof body.connector_id === "string" ? body.connector_id : null,
        status: "open",
        note: typeof body.note === "string" && body.note.trim() ? body.note.trim() : null,
        values,
        requester_email: "dana@acme.test",
        created_at: new Date().toISOString(),
        expires_at: new Date(Date.now() + 14 * 86400_000).toISOString(),
      };
      store.handoffs.push(h);
      connectSave(store);
      return json({ id: h.id, url: `${webUrl()}/handoff/${token}`, expires_at: h.expires_at }, 201);
    }
  }
  return null;
}

function connectorsRoute(method: string, p: string, body: Record<string, unknown>, isAdmin: boolean, bearer = ""): Response | null {
  if (!p.startsWith("/v1/connectors")) return null;
  const s = load();
  if (!s.connectors || !s.connectorRuns) {
    const seeded = seedConnectors();
    s.connectors = seeded.list;
    s.connectorRuns = seeded.runs;
  }
  if (!s.connectors.some((c) => c.id === "conn-drive-oauth")) {
    // Stores from before the connect framework get the sign-in connector that needs reconnecting.
    const seeded = seedConnectors();
    s.connectors.push(seeded.list.find((c) => c.id === "conn-drive-oauth")!);
    s.connectorRuns["conn-drive-oauth"] = seeded.runs["conn-drive-oauth"];
  }
  const cr = connectRoute(method, p, body, isAdmin, bearer, s as { connectors: MockConnector[]; connectorRuns: Record<string, ConnectorRun[]> });
  if (cr) return cr;
  const settle = (id: string) => {
    for (const r of s.connectorRuns![id] ?? [])
      if (r.status === "running" && Date.now() - Date.parse(r.started_at) > 3500) {
        r.status = "completed";
        r.finished_at = new Date().toISOString();
        r.docs_upserted = 5;
        r.docs_deleted = 0;
      }
  };
  const view = (c: MockConnector): Connector => {
    settle(c.id);
    const paused = !!c.paused;
    return { ...c, documents: c.documents ?? 0, status: c.status === "needs_reauth" ? "needs_reauth" : paused ? "paused" : "active", last_run: s.connectorRuns![c.id]?.[0] ?? null, next_run_at: nextRun(c.schedule_cron, paused) };
  };
  const checkRoot = (cfg: unknown, kind: unknown): Response | null => {
    if (kind !== "files") return null;
    const root = String((cfg as { root?: string } | undefined)?.root ?? "");
    if (!APPROVED_ROOTS.some((a) => root === a || root.startsWith(`${a}/`)))
      return err(400, "root_not_allowed", `Folder ${root || "(empty)"} is not under an approved root`);
    return null;
  };
  const writeAccess = isAdmin ? null : err(403, "forbidden", "Admin role required");

  if (p === "/v1/connectors" && method === "GET")
    return json({ connectors: s.connectors.map(view), default_files_root: DEFAULT_ROOT });
  if (p === "/v1/connectors" && method === "POST") {
    if (writeAccess) return writeAccess;
    const bad = checkRoot(body.config, body.kind);
    if (bad) return bad;
    if (body.kind === "gdrive") {
      const d = diagnose("gdrive", "credentials", (body.config as Record<string, unknown>) ?? {});
      if (!diagOk(d)) return json({ error: { code: "invalid_config", message: "The connection check failed", details: { diagnostics: d } } }, 400);
    }
    const c: MockConnector = {
      id: `conn-${uid()}`,
      kind: body.kind as Connector["kind"],
      name: String(body.name ?? "Untitled"),
      config: (body.config as Record<string, unknown>) ?? {},
      schedule_cron: body.schedule_cron === undefined ? "*/15 * * * *" : String(body.schedule_cron),
      status: "active",
      created_at: new Date().toISOString(),
    };
    if (c.kind === "gdrive" && c.config.service_account_json) c.config = { ...c.config, service_account_json: "***" };
    s.connectors.push(c);
    s.connectorRuns[c.id] = [];
    save();
    return json(view(c), 201);
  }
  const m = p.match(/^\/v1\/connectors\/([^/]+)(\/sync|\/runs|\/details)?$/);
  if (!m) return null;
  const c = s.connectors.find((x) => x.id === m[1]);
  if (!c) return err(404, "not_found", "connector not found");
  if (m[2] === "/runs" && method === "GET") {
    settle(c.id);
    return json({ runs: s.connectorRuns[c.id] ?? [] });
  }
  if (m[2] === "/details" && method === "GET") {
    settle(c.id);
    const files = c.id === "conn-drive" ? DRIVE_SKIPPED.map((f) => ({ source_id: f.source_id, title: f.title, reason: f.reason, detail: f.detail, uri: f.uri, content_type: f.content_type, at: isoAgo(f.minAgo) })) : [];
    const reasons: Record<string, number> = {};
    for (const f of files) reasons[f.reason] = (reasons[f.reason] ?? 0) + 1;
    const runs = (s.connectorRuns[c.id] ?? []).map((r) => ({
      id: r.id,
      status: r.status,
      started_at: r.started_at,
      finished_at: r.finished_at,
      docs_upserted: r.docs_upserted,
      docs_deleted: r.docs_deleted,
      docs_skipped: r.docs_skipped ?? 0,
      docs_unchanged: r.docs_unchanged ?? 0,
      skip_reasons: r.skip_reasons ?? {},
      errors: r.errors,
      error: r.error ?? null,
    }));
    return json({ connector_id: c.id, documents: c.documents ?? 0, runs, skipped_files: files, skipped_total: files.length, skip_reasons: reasons });
  }
  if (writeAccess) return writeAccess;
  if (m[2] === "/sync" && method === "POST") {
    settle(c.id);
    if (s.connectorRuns[c.id]?.[0]?.status === "running") return err(409, "sync_running", "A sync is already running");
    const bad = checkRoot(c.config, c.kind);
    const r: ConnectorRun = {
      id: `sr-${uid()}`,
      status: bad ? "failed" : "running",
      started_at: new Date().toISOString(),
      finished_at: bad ? new Date().toISOString() : null,
      docs_upserted: 0,
      docs_deleted: 0,
      errors: bad ? 1 : 0,
      error: bad ? "root_not_allowed" : null,
    };
    (s.connectorRuns[c.id] ??= []).unshift(r);
    save();
    return json({ workflow_id: `wf-${r.id}`, connector_id: c.id }, 202);
  }
  if (!m[2] && method === "PATCH") {
    if (body.config !== undefined) {
      const bad = checkRoot(body.config, c.kind);
      if (bad) return bad;
      c.config = body.config as Record<string, unknown>;
      if (c.kind === "gdrive" && c.config.service_account_json) c.config = { ...c.config, service_account_json: "***" };
    }
    if (typeof body.name === "string") c.name = body.name;
    if (typeof body.schedule_cron === "string") c.schedule_cron = body.schedule_cron;
    if (typeof body.paused === "boolean") c.paused = body.paused;
    save();
    return json(view(c));
  }
  if (!m[2] && method === "DELETE") {
    s.connectors = s.connectors.filter((x) => x.id !== c.id);
    save();
    return new Response(null, { status: 204 });
  }
  return null;
}

// ---- SSO + sessions (contract item 8) ----
// Bearers starting "ass_" are SSO sessions; "ass_expired…" answers 401 session_expired everywhere.
// The client secret is kept here but never returned: only client_secret_set.
interface MockSso {
  issuer: string;
  client_id: string;
  client_secret: string | null;
  groups_claim: string;
  allowed_domains: string[];
  enabled: boolean;
  updated_at: string;
}
let sso: MockSso | null = null;
const MOCK_SESSIONS_SEED = () => [
  { id: "ses-laptop", prefix: "ass_Lp7Qe2Xa", created_at: ago(30), last_used_at: ago(2), expires_at: ago(-6) },
  { id: "ses-phone", prefix: "ass_Ph0nE91k", created_at: ago(5), last_used_at: ago(4), expires_at: ago(-7) },
];
let authSessions: { id: string; prefix: string; created_at: string; last_used_at: string | null; expires_at: string }[] = MOCK_SESSIONS_SEED();
const revokedSessions = new Set<string>();
const sessionPrefix = (bearer: string) => bearer.slice(0, 12);

function ssoView() {
  const origin = webUrl();
  return {
    configured: !!sso,
    issuer: sso?.issuer ?? null,
    client_id: sso?.client_id ?? null,
    client_secret_set: !!sso?.client_secret,
    groups_claim: sso?.groups_claim ?? "groups",
    allowed_domains: sso?.allowed_domains ?? [],
    enabled: sso?.enabled ?? false,
    redirect_uri: "http://localhost:8180/v1/auth/oidc/callback",
    sign_in_url: `${origin}/?workspace=acme`,
    updated_at: sso?.updated_at ?? null,
  };
}
const issuerOk = (v: string) => /^https:\/\/[^\s/]+/.test(v) || /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?(\/|$)/.test(v);

/** Handles /v1/auth/* and admin /v1/tenant/sso*; null = not an SSO route. */
function ssoRoute(method: string, p: string, body: Record<string, unknown>, bearer: string, isAdmin: boolean): Response | null {
  const isSession = bearer.startsWith("ass_");
  if (p === "/v1/auth/signout" && method === "POST") {
    if (isSession) {
      revokedSessions.add(sessionPrefix(bearer));
      authSessions = authSessions.filter((x) => x.prefix !== sessionPrefix(bearer));
    }
    mockSetSession(null); // the API clears the cookie
    return new Response(null, { status: 204 });
  }
  if (p === "/v1/auth/sessions" && method === "GET") {
    if (isSession && !authSessions.some((x) => x.prefix === sessionPrefix(bearer)))
      authSessions.unshift({ id: `ses-${uid()}`, prefix: sessionPrefix(bearer), created_at: new Date().toISOString(), last_used_at: new Date().toISOString(), expires_at: ago(-12) });
    return json(authSessions.map((x) => ({ ...x, current: isSession && x.prefix === sessionPrefix(bearer) })));
  }
  const m = p.match(/^\/v1\/auth\/sessions\/([^/]+)$/);
  if (m && method === "DELETE") {
    const x = authSessions.find((y) => y.id === decodeURIComponent(m[1]));
    if (!x) return err(404, "not_found", "session not found");
    revokedSessions.add(x.prefix);
    authSessions = authSessions.filter((y) => y !== x);
    return new Response(null, { status: 204 });
  }
  if (!p.startsWith("/v1/tenant/sso") || !isAdmin) return null;
  if (p === "/v1/tenant/sso" && method === "GET") return json(ssoView());
  if (p === "/v1/tenant/sso" && method === "PUT") {
    const issuer = String(body.issuer ?? "").trim();
    const client_id = String(body.client_id ?? "").trim();
    if (!issuer || !client_id) return err(422, "invalid_request", "issuer and client_id are required");
    if (!issuerOk(issuer)) return err(400, "invalid_issuer", "issuer must be an https URL (http only for localhost)");
    const secret = body.client_secret === undefined ? (sso?.client_secret ?? null) : String(body.client_secret) || null;
    sso = {
      issuer,
      client_id,
      client_secret: secret,
      groups_claim: String(body.groups_claim ?? "").trim() || "groups",
      allowed_domains: Array.isArray(body.allowed_domains) ? (body.allowed_domains as string[]) : (sso?.allowed_domains ?? []),
      enabled: body.enabled === undefined ? (sso?.enabled ?? true) : !!body.enabled,
      updated_at: new Date().toISOString(),
    };
    return json(ssoView());
  }
  if (p === "/v1/tenant/sso" && method === "DELETE") {
    sso = null;
    return new Response(null, { status: 204 });
  }
  if (p === "/v1/tenant/sso/test" && method === "POST") {
    const issuer = String(body.issuer ?? sso?.issuer ?? "").trim();
    if (!issuer) return err(404, "sso_not_configured", "SSO is not configured for this workspace");
    const bad = issuer.includes("bad") || !issuerOk(issuer);
    const checks = [
      { name: "discovery", ok: !bad, detail: bad ? `GET ${issuer}/.well-known/openid-configuration failed: 404` : "openid-configuration fetched" },
      { name: "issuer_match", ok: !bad, detail: bad ? "skipped: no discovery document" : "issuer in the document matches" },
      { name: "jwks", ok: !bad, detail: bad ? "skipped: no discovery document" : "2 signing keys" },
      { name: "code_flow", ok: !bad, detail: bad ? "skipped: no discovery document" : "authorization code + S256 supported" },
    ];
    return json({ ok: !bad, issuer, checks });
  }
  return null;
}

// ---- simulated session cookie ----
// The real API sets an HttpOnly `as_session` cookie that page JavaScript never sees. The in-browser mock has no
// cookie jar, so it keeps the "cookie" here: the credential the session was minted from (an API key such as
// "member_x" / "svc_search", or an "ass_…" SSO session), which keeps the persona magic values working.
// Mock mode only: persisted under its own key so a reload stays signed in, like a real cookie would.
const JAR_KEY = "agentsearch.mock.cookie";
let jar: string | null | undefined;
let csrf = "";
const newCsrf = () => `csrf_${uid().replace(/-/g, "").slice(0, 16)}`;
function jarGet(): string | null {
  // Read through on every request, like a browser's cookie jar (another tab may have signed in or out).
  try {
    if (typeof window !== "undefined" && window.localStorage) jar = window.localStorage.getItem(JAR_KEY);
  } catch {
    /* storage disabled: keep the in-memory value */
  }
  if (jar && !csrf) csrf = newCsrf();
  return jar ?? null;
}
/** Mock only: set or clear the simulated session cookie (tests, and the mock SSO round trip). */
export function mockSetSession(credential: string | null): void {
  jar = credential;
  csrf = credential ? newCsrf() : "";
  try {
    if (typeof window === "undefined" || !window.localStorage) return;
    if (credential) window.localStorage.setItem(JAR_KEY, credential);
    else window.localStorage.removeItem(JAR_KEY);
  } catch {
    /* storage disabled */
  }
}
/** Mock only (tests): rotate the CSRF token server-side so the client's copy goes stale. */
export function mockRotateCsrf(): void {
  csrf = newCsrf();
}
const sessionBody = (cred: string) => ({
  signed_in: true,
  csrf_token: csrf,
  expires_at: ago(-12),
  via: cred.startsWith("ass_") ? "sso" : "key",
});

export const mockFetch: typeof fetch = async (input, init) => {
  const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url);
  const method = (init?.method ?? "GET").toUpperCase();
  const headers = new Headers(init?.headers);
  const body = init?.body ? JSON.parse(String(init.body)) : {};
  const p = url.pathname;
  const s = load();
  await wait(80 + Math.random() * 120, init?.signal);

  if (p === "/v1/signup/config" && method === "GET") return json({ mode: "invite", google_sign_in: true });
  if (p === "/v1/auth/google/choose" && method === "POST") {
    const ws = String((body as Record<string, unknown>)?.workspace ?? "acme");
    mockSetSession(`ass_mock${Date.now().toString(36)}`);
    return json({ return_to: "/chat", workspace: ws });
  }
  if (p === "/v1/auth/session" && method === "POST") {
    // Any key of 8+ characters signs in, except ones starting "bad"; the "cookie" is the key itself (see jar).
    const key = String((body as Record<string, unknown>)?.api_key ?? "").trim();
    if (key.length < 8 || key.startsWith("bad") || key.startsWith("ass_expired")) return err(401, "unauthenticated", "Missing or invalid API key");
    mockSetSession(key);
    return json(sessionBody(key));
  }
  if (p === "/v1/signup" && method === "POST") {
    if (body.invite_code === "inv_closed") return err(403, "signup_closed", "Sign-up is closed");
    if (body.invite_code !== "inv_demo") return err(400, "invalid_invite", "Invite is not valid");
    if (["acme", "taken"].includes(String(body.workspace))) return err(409, "workspace_taken", "Workspace name is taken");
    return json(
      { tenant_id: uid(), user_id: uid(), api_key: newKey(), workspace: body.workspace, budget_usd: 10 },
      201,
    );
  }

  const pub = publicHandoffRoute(method, p, body);
  if (pub) return pub;

  // The browser never sends Authorization any more; the session "cookie" goes unless credentials are omitted.
  const bearer = init?.credentials === "omit" ? null : jarGet();
  if (!bearer) return err(401, "unauthenticated", "Missing or invalid API key");
  if (bearer.startsWith("ass_expired")) return err(401, "session_expired", "your session has expired; sign in again");
  if (bearer.startsWith("ass_") && revokedSessions.has(sessionPrefix(bearer))) return err(401, "unauthenticated", "Missing or invalid API key");
  if (p === "/v1/auth/session" && method === "GET") return json(sessionBody(bearer));
  // Cookie-authenticated unsafe requests need the CSRF token (the real API also checks Origin).
  if (!["GET", "HEAD", "OPTIONS"].includes(method) && headers.get("X-CSRF-Token") !== csrf) return err(403, "csrf_failed", "CSRF token missing or invalid");
  const isService = bearer.startsWith("svc_");
  const role: Role = bearer.startsWith("auditor") ? "auditor" : bearer.startsWith("secadmin") ? "security_admin" : bearer.startsWith("member") || isService ? "member" : "admin";
  const isAdmin = role === "admin";
  if (isService && (p.startsWith("/v1/tenant") || p.startsWith("/v1/keys"))) return err(403, "forbidden", "Service accounts cannot use this endpoint");
  if (isService) {
    const need = requiredScope(p);
    if (need && !svcScopes(bearer).some((x) => x === "*" || x === need)) return err(403, "insufficient_scope", `This key lacks the "${need}" scope`);
  }
  const sr = ssoRoute(method, p, body, bearer, isAdmin);
  if (sr) return sr;
  const adm = await adminRoute(method, p, url, body, role, {
    bearer,
    signal: init?.signal,
    users: () => tenancy.users,
    connectors: () => {
      if (!s.connectors) s.connectors = seedConnectors().list;
      return s.connectors;
    },
    auditFiltered,
  });
  if (adm) return adm;
  if (p.startsWith("/v1/tenant/") && (isAdmin || (p.startsWith("/v1/tenant/audit") && can(role, "audit.read")))) {
    const ar = auditServiceRoute(method, p, url, body, bearer.includes("empty"));
    if (ar) return ar;
  }
  if (p === "/v1/tenant/onboarding" && method === "GET") {
    const o = bearer.includes("fresh");
    return json({
      has_connector: !o,
      has_documents: !o,
      first_sync_status: o ? "none" : "completed",
      members: o ? 1 : 3,
      role,
      dismissed: s.onboardingDismissed ?? false,
      has_asked: !o,
      documents: o ? 0 : (s.connectors ?? []).reduce((n, c) => n + (c.documents ?? 0), 0) || CORPUS.length,
      sample_titles: o ? [] : CORPUS.slice(0, 2).map((d) => d.title),
    });
  }
  if (p === "/v1/tenant/onboarding/dismiss" && method === "POST") {
    s.onboardingDismissed = true;
    save();
    return new Response(null, { status: 204 });
  }
  if (p.startsWith("/v1/documents/") && method === "GET") {
    const id = decodeURIComponent(p.slice("/v1/documents/".length));
    const d = CORPUS.find((x) => x.doc_id === id);
    if (!d) return err(404, "not_found", "document not found");
    return json({
      doc_id: d.doc_id,
      version: d.doc_version,
      title: d.title,
      source_name: d.source_name,
      source_kind: d.source_kind,
      label: d.label,
      external_url: null,
      source_updated_at: d.source_updated_at,
      content: `${d.title}\n\n${d.excerpt.split(" … ").join("\n\nMore detail follows in this section of the document.\n\n")}\n\nEnd of document.`,
    });
  }
  const tr = tenancyRoute(method, p, body, isAdmin);
  if (tr) return tr;

  if (p === "/v1/me" && method === "GET")
    return json({
      tenant_id: "7d1c3c0e-0000-4000-8000-00000000acme",
      user_id: "5b2f9a10-0000-4000-8000-0000000a11ce",
      email: isService ? "bot@service.acme" : "alice@acme.test",
      principals: ["group:eng", "public", "user:alice@acme.test"],
      role,
      kind: isService ? "service" : "human",
      scopes: isService ? svcScopes(bearer) : ["*"],
      auth: bearer.startsWith("ass_") ? "session" : "key",
      session_expires_at: bearer.startsWith("ass_") ? ago(-12) : null,
      workspace: "acme",
      signed_in_via: bearer.startsWith("ass_") ? "sso" : "key",
    });
  const budget = mockBudget(s.spent, bearer.includes("low"));
  if (p === "/v1/budget" && method === "GET") return json(budget.body);
  const connRoute = connectorsRoute(method, p, body, isAdmin, bearer);
  if (connRoute) return connRoute;
  if (p === "/v1/search" && method === "POST") {
    if (!body.objective) return err(422, "validation_error", "objective is required");
    return json(search(body));
  }
  if (p === "/v1/chat/sessions" && method === "GET") {
    const sorted = [...s.sessions].sort((a, b) => (b.updated_at ?? b.created_at).localeCompare(a.updated_at ?? a.created_at));
    return json({
      sessions: sorted.map(({ runs: ids, ...pub }) => ({
        ...pub,
        title: pub.title ?? "",
        updated_at: pub.updated_at ?? pub.created_at,
        message_count: ids.length * 2,
        last_message_preview: String(((ids.length ? getRun(ids[ids.length - 1])?.input : null) as { message?: string } | null)?.message ?? ""),
      })),
      next_cursor: null,
    });
  }
  if (p === "/v1/chat/sessions" && method === "POST") {
    const sess: MockSession = {
      id: `sess-${uid()}`,
      title: body.title ?? null,
      active_run_id: null,
      created_at: new Date().toISOString(),
      runs: [],
    };
    s.sessions.push(sess);
    save();
    const { runs: _r, ...pub } = sess;
    void _r;
    return json(pub, 201);
  }
  if (p === "/v1/chat/messages" && method === "POST") {
    let sess = body.session_id ? s.sessions.find((x) => x.id === body.session_id) : undefined;
    if (body.session_id && !sess) return err(404, "not_found", "session not found");
    if (sess?.active_run_id) {
      const ar = getRun(sess.active_run_id);
      if (ar) settleIfDue(ar);
      else sess.active_run_id = null;
    }
    if (!sess) {
      const poor = unaffordable(budget, body.tier ?? "base");
      if (poor) return poor;
      sess = { id: `sess-${uid()}`, title: String(body.message ?? "").slice(0, 80) || null, active_run_id: null, created_at: new Date().toISOString(), runs: [] };
      s.sessions.push(sess);
    }
    return sendChat(sess, body, budget);
  }
  if (p === "/v1/suggest" && method === "GET") {
    return json(suggest(url.searchParams.get("q") ?? "", Number(url.searchParams.get("limit")) || 8, s));
  }
  let m = p.match(/^\/v1\/chat\/sessions\/([^/]+)(\/messages)?$/);
  if (m) {
    const sess = s.sessions.find((x) => x.id === m![1]);
    if (!sess) return err(404, "not_found", "session not found");
    if (sess.active_run_id) {
      const ar = getRun(sess.active_run_id);
      if (ar) settleIfDue(ar);
      else sess.active_run_id = null; // lost on reload
    }
    if (!m[2] && method === "PATCH") {
      sess.title = String(body.title ?? "").trim() || sess.title;
      save();
      return json({ id: sess.id, title: sess.title });
    }
    if (!m[2] && method === "DELETE") {
      s.sessions = s.sessions.filter((x) => x.id !== sess.id);
      save();
      return new Response(null, { status: 204 });
    }
    if (!m[2] && method === "GET") {
      const { runs: ids, ...pub } = sess;
      const list = ids.map((id) => getRun(id)).filter((r): r is MockRun => !!r).map(publicRun);
      return json({ ...pub, runs: list });
    }
    if (m[2] && method === "POST") return sendChat(sess, body, budget);
  }
  if (p === "/v1/research" && method === "POST") {
    const poor = unaffordable(budget, body.tier ?? "base");
    if (poor) return poor;
    const r = startRun("research", body.tier ?? "base", body);
    return json({ run_id: r.id }, 202);
  }
  m = p.match(/^\/v1\/runs\/([^/]+)(\/events|\/cancel)?$/);
  if (m) {
    const r = getRun(m[1]);
    if (!r) return err(404, "not_found", "run not found");
    if (m[2] === "/events" && method === "GET") {
      const last = headers.get("Last-Event-ID");
      return eventStream(r, last === null ? null : Number(last), init?.signal);
    }
    if (m[2] === "/cancel" && method === "POST") {
      cancelRun(r);
      return json({ ok: true }, 202);
    }
    if (!m[2] && method === "GET") return json(publicRun(r));
  }
  if (p === "/v1/monitors" && method === "GET") return json({ monitors: s.monitors });
  if (p === "/v1/monitors" && method === "POST") {
    if (!body.query) return err(422, "validation_error", "query is required");
    const mon: Monitor = {
      id: `mon-${uid()}`,
      query: body.query,
      webhook_url: body.webhook_url ?? null,
      active: true,
      created_at: new Date().toISOString(),
    };
    s.monitors.push(mon);
    save();
    return json(mon, 201);
  }
  if (p === "/v1/monitors/notifications" && method === "GET") return json({ notifications: [], unread: 0 });
  if (p === "/v1/monitors/notifications/seen" && method === "POST") return new Response(null, { status: 204 });
  m = p.match(/^\/v1\/monitors\/([^/]+)(\/events)?$/);
  if (m) {
    const mon = s.monitors.find((x) => x.id === m![1]);
    if (!mon) return err(404, "not_found", "monitor not found");
    if (m[2] && method === "GET") {
      const events: MonitorEvent[] =
        mon.id === "mon-seed-1"
          ? [
              {
                id: "mev-2",
                monitor_id: mon.id,
                doc_id: CORPUS[0].doc_id,
                doc_version: 3,
                created_at: "2026-12-10T14:02:00Z",
                delivered_at: null,
                attempts: 2,
                last_error: "connect ECONNREFUSED 127.0.0.1:9999",
              },
              {
                id: "mev-1",
                monitor_id: mon.id,
                doc_id: CORPUS[2].doc_id,
                doc_version: 1,
                created_at: "2026-12-09T09:30:00Z",
                delivered_at: "2026-12-09T09:30:02Z",
                attempts: 1,
              },
            ]
          : [];
      return json({ events });
    }
    if (!m[2] && method === "DELETE") {
      s.monitors = s.monitors.filter((x) => x.id !== mon.id);
      save();
      return new Response(null, { status: 204 });
    }
  }
  return err(404, "not_found", `mock: no route for ${method} ${p}`);
};

