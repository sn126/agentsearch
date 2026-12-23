"use client";

import { useEffect, useReducer, useRef } from "react";
import { api } from "./api";
import { LostConnectionError } from "./sse";
import type { RunEvent, Source } from "./types";

export interface RunView {
  events: RunEvent[]; // non-delta events, for the step trace
  answer: string;
  sources: Record<string, Source>;
  state: string; // last `state` event, or "connecting"
  final: RunEvent | null;
  error: string | null;
  /** `error.code` of the failure (SSE `error` event), when known. */
  errorCode: string | null;
  connection: "connecting" | "open" | "reconnecting" | "closed";
  /** The stream gave up reconnecting; the run may still be going. Not done: the UI offers a retry. */
  lost: boolean;
  reconnects: number;
  /** Highest seq applied, to resume after a manual retry without replaying deltas. */
  lastSeq: number;
  progress: { sources_considered?: number; sources_read?: number; step?: number };
}

export const emptyRunView: RunView = {
  events: [],
  answer: "",
  sources: {},
  state: "connecting",
  final: null,
  error: null,
  errorCode: null,
  connection: "connecting",
  lost: false,
  reconnects: 0,
  lastSeq: -1,
  progress: {},
};

/** Stream state is keyed by run id: a new id never inherits the previous run's view. */
export interface StreamState {
  runId: string | null;
  view: RunView;
}
export const emptyStream: StreamState = { runId: null, view: emptyRunView };

type ViewAction =
  | { t: "event"; e: RunEvent }
  | { t: "conn"; state: "connecting" | "open" | "reconnecting" }
  | { t: "closed"; error?: string; lost?: boolean };
export type StreamAction = ViewAction & { runId: string };

/** The view for `runId`; empty unless the state belongs to that run. */
export const viewFor = (s: StreamState, runId: string | null): RunView => (runId !== null && s.runId === runId ? s.view : emptyRunView);

/** Pure reducer: applies one already-deduplicated event to the view. */
export function applyEvent(v: RunView, e: RunEvent): RunView {
  const d = e.data;
  switch (e.type) {
    case "delta":
      return { ...v, answer: v.answer + String(d.text ?? d.delta ?? "") };
    case "source": {
      const s = d as unknown as Source;
      return { ...v, sources: { ...v.sources, [s.sid]: s }, events: [...v.events, e] };
    }
    case "state":
      return { ...v, state: String(d.state ?? d.status ?? v.state), events: [...v.events, e] };
    case "progress":
      return { ...v, progress: { ...v.progress, ...(d as RunView["progress"]) }, events: [...v.events, e] };
    case "final": {
      // the stored answer has no trailing Support/Confidence lines and no citations when nothing supports it
      const answer = (d.output as { answer?: unknown } | null | undefined)?.answer;
      return { ...v, answer: typeof answer === "string" ? answer : v.answer, final: e, state: String(d.status ?? "completed"), events: [...v.events, e] };
    }
    case "error": {
      const inner = (d.error && typeof d.error === "object" ? d.error : d) as { code?: unknown; message?: unknown };
      return {
        ...v,
        state: "failed",
        error: String(inner.message ?? inner.code ?? "run failed"),
        errorCode: inner.code ? String(inner.code) : null,
        events: [...v.events, e],
      };
    }
    default:
      return { ...v, events: [...v.events, e] };
  }
}

function viewReducer(v: RunView, a: ViewAction): RunView {
  switch (a.t) {
    case "event":
      return { ...applyEvent(v, a.e), lastSeq: Math.max(v.lastSeq, a.e.seq) };
    case "conn":
      return {
        ...v,
        lost: false,
        connection: a.state,
        reconnects: a.state === "reconnecting" ? v.reconnects + 1 : v.reconnects,
      };
    case "closed":
      return a.lost ? { ...v, connection: "closed", lost: true } : { ...v, connection: "closed", error: a.error ?? v.error };
  }
}

export function streamReducer(s: StreamState, a: StreamAction): StreamState {
  // First action for a new run id starts from an empty view; late actions of the old run are
  // dropped by the caller aborting its stream, and never leak into the new run's view.
  const base = s.runId === a.runId ? s.view : emptyRunView;
  return { runId: a.runId, view: viewReducer(base, a) };
}

/**
 * Follows a run's events while `runId` is set. Deltas are deduplicated by seq in lib/sse.ts. Bump `attempt` to
 * reconnect after the stream gave up (`view.lost`); it resumes after the last seq already shown.
 */
export function useRunStream(runId: string | null, attempt = 0): RunView {
  const [state, dispatch] = useReducer(streamReducer, emptyStream);
  const seen = useRef<{ runId: string | null; seq: number }>({ runId: null, seq: -1 });
  useEffect(() => {
    if (!runId) return;
    const ctl = new AbortController();
    const after = seen.current.runId === runId ? seen.current.seq : -1;
    if (after >= 0) dispatch({ runId, t: "conn", state: "connecting" });
    api
      .followRun(
        runId,
        (e) => {
          seen.current = { runId, seq: e.seq };
          dispatch({ runId, t: "event", e });
        },
        ctl.signal,
        (c) => dispatch({ runId, t: "conn", state: c }),
        after,
      )
      .then(() => !ctl.signal.aborted && dispatch({ runId, t: "closed" }))
      .catch(
        (err: Error) =>
          !ctl.signal.aborted && dispatch({ runId, t: "closed", error: err.message, lost: err instanceof LostConnectionError }),
      );
    return () => ctl.abort();
  }, [runId, attempt]);
  return viewFor(state, runId);
}

export const isRunDone = (v: RunView) =>
  v.final !== null || ["completed", "failed", "cancelled"].includes(v.state) || (v.connection === "closed" && !v.lost);
