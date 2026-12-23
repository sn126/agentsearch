// What the user sees while an answer is being made: the route the server chose, and the research loop's steps
// derived from the run's events (pure, so it is unit tested; components/chat/ProgressSteps.tsx renders it).

import type { AnswerPath, Basis, RunEvent } from "./types";

export interface Route {
  path?: AnswerPath;
  reason?: string;
}

/** The early `state: routing` event of a run, if any. A run that calls tools is a research run. */
export function routeOf(events: RunEvent[]): Route {
  const r = events.find((e) => e.type === "state" && e.data.state === "routing");
  const path = r?.data.path;
  if (path === "quick" || path === "research") return { path, reason: typeof r?.data.reason === "string" ? r.data.reason : undefined };
  if (events.some((e) => e.type === "tool_call")) return { path: "research" };
  return {};
}

export interface ProgressStep {
  key: string;
  label: string;
  /** Extra detail, such as how many results a search returned. */
  detail?: string;
  state: "done" | "active";
}

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

const clip = (s: string, n = 90) => (s.length > n ? `${s.slice(0, n - 1).trimEnd()}…` : s);

const asList = (v: unknown): string => {
  if (Array.isArray(v)) return clip(v.map(String).filter(Boolean).join(", "));
  return typeof v === "string" ? clip(v.trim()) : "";
};

function toolLabel(name: string, input: Record<string, unknown>): string {
  switch (name) {
    case "search": {
      const what = asList(input.objective) || asList(input.queries);
      return what ? `Searching: ${what}` : "Searching";
    }
    case "list_documents": {
      const what = asList(input.title_terms) || asList(input.query);
      return what ? `Listing documents: ${what}` : "Listing documents";
    }
    case "query_documents": {
      const t = typeof input.doc_type === "string" ? input.doc_type.replace(/_/g, " ") : "document";
      const agg = input.aggregate === "count" ? "Counting" : input.aggregate === "sum" ? "Totalling" : "Querying";
      return `${agg} ${t}s`;
    }
    case "extract": {
      const ids = Array.isArray(input.doc_ids) ? input.doc_ids.length : 0;
      return ids ? `Reading ${plural(ids, "document")}` : "Reading documents";
    }
    default:
      return name.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
  }
}

function resultDetail(name: string, d: Record<string, unknown>): string | undefined {
  const n = typeof d.n_results === "number" ? d.n_results : Array.isArray(d.results) ? d.results.length : null;
  if (n === null) return undefined;
  if (name === "extract") return undefined; // the label already says how many are read
  if (name === "query_documents" && typeof d.total === "number") return `${plural(d.total, "match", "matches")}`;
  return plural(n, "result");
}

export interface ProgressInput {
  events: RunEvent[];
  /** Answer text streamed so far. */
  answer: string;
  /** The run ended (completed, failed, cancelled). */
  done: boolean;
  /** Instant sources returned with the send, when the events have not replayed them yet. */
  instantCount?: number;
}

/**
 * The research progress list: "Found N sources" (the instant results), "Planning" (running, before the first tool
 * call), one step per tool call, then "Writing the answer" once answer text arrives. The last step is in progress
 * until the run ends; everything before it is done.
 */
export function progressSteps({ events, answer, done, instantCount = 0 }: ProgressInput): ProgressStep[] {
  const steps: Omit<ProgressStep, "state">[] = [];
  // Sources that arrived before the loop started are the instant ones (the stream replays them).
  let instant = 0;
  let running = false;
  for (const e of events) {
    if (e.type === "source" && !running) instant++;
    if (e.type === "state" && e.data.state !== "routing") running = true;
    if (e.type === "tool_call" || e.type === "tool_result" || e.type === "progress" || e.type === "delta") running = true;
  }
  const found = Math.max(instant, instantCount);
  if (found > 0) steps.push({ key: "found", label: `Found ${plural(found, "source")}` });
  if (running || events.length > 0) steps.push({ key: "plan", label: "Planning" });

  let lastTool: { name: string; i: number } | null = null;
  for (const e of events) {
    const d = e.data as Record<string, unknown>;
    if (e.type === "tool_call") {
      const name = String(d.name ?? "tool");
      const input = (d.input ?? d.args ?? {}) as Record<string, unknown>;
      const label = toolLabel(name, input);
      const prev = steps[steps.length - 1];
      if (prev && prev.label === label) {
        lastTool = { name, i: steps.length - 1 };
        continue; // the same step again (e.g. a repeated search): one line
      }
      steps.push({ key: `t${e.seq}`, label });
      lastTool = { name, i: steps.length - 1 };
    } else if (e.type === "tool_result" && lastTool) {
      const detail = resultDetail(lastTool.name, d);
      if (detail) steps[lastTool.i] = { ...steps[lastTool.i], detail };
    }
  }
  if (answer.length > 0) steps.push({ key: "write", label: "Writing the answer" });
  return steps.map((s, i) => ({ ...s, state: done || i < steps.length - 1 ? "done" : "active" }));
}

/** Citation markers in an answer. */
export const citedSids = (text: string): string[] => [...new Set([...text.matchAll(/\[(S\d+)\]/g)].map((m) => m[1]))];

const NOT_FOUND = /\b(could not find|couldn't find|can't find|cannot find|no (relevant )?information|not (found|mentioned|covered)|no (documents|sources) (mention|cover))\b/i;

/**
 * A quick answer worth researching further: the model's confidence is low or none, or the answer is short, has no
 * citations, or says it found nothing. The UI makes "Research deeper" prominent then.
 */
export function isWeakAnswer(answer: string, basis?: Basis | null): boolean {
  const conf: string | undefined = basis?.answer?.confidence;
  if (conf === "low" || conf === "none") return true;
  const text = answer.trim();
  if (!text) return true;
  if (citedSids(text).length === 0) return true;
  if (NOT_FOUND.test(text)) return true;
  return text.replace(/\[S\d+\]/g, "").length < 120;
}
