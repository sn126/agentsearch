// SSE over fetch (not EventSource): we control resume (Last-Event-ID on our own reconnects), status checks and
// backoff. Auth is the session cookie (`credentials: "include"`), never a header from browser storage.
// `GET /v1/runs/{id}/events` emits `id: <seq>`; reconnecting with `Last-Event-ID` resumes;
// with no Last-Event-ID the full trace replays from seq 0.

import type { Run, RunEvent } from "./types";

export interface SseMessage {
  id: string | null;
  event: string;
  data: string;
  retry: number | null;
}

/**
 * Incremental parser for the text/event-stream format (WHATWG HTML §9.2).
 * Feed it decoded text chunks of any size; it calls `onMessage` once per dispatched event.
 */
export class SseParser {
  private buf = "";
  private pendingCR = false;
  private data: string[] = [];
  private event = "";
  private id: string | null = null;
  private retry: number | null = null;

  constructor(private readonly onMessage: (m: SseMessage) => void) {}

  feed(chunk: string): void {
    let text = chunk;
    // A "\r\n" split across chunks: the "\r" already ended the line, so drop the "\n".
    if (this.pendingCR && text.startsWith("\n")) text = text.slice(1);
    this.pendingCR = false;
    this.buf += text;

    let start = 0;
    for (let i = 0; i < this.buf.length; i++) {
      const c = this.buf[i];
      if (c !== "\n" && c !== "\r") continue;
      this.line(this.buf.slice(start, i));
      if (c === "\r") {
        if (i + 1 === this.buf.length) this.pendingCR = true;
        else if (this.buf[i + 1] === "\n") i++;
      }
      start = i + 1;
    }
    this.buf = this.buf.slice(start);
  }

  private line(line: string): void {
    if (line === "") return this.dispatch();
    if (line.startsWith(":")) return; // comment / keep-alive
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    switch (field) {
      case "data":
        this.data.push(value);
        break;
      case "event":
        this.event = value;
        break;
      case "id":
        if (!value.includes("\0")) this.id = value;
        break;
      case "retry":
        if (/^\d+$/.test(value)) this.retry = Number(value);
        break;
    }
  }

  private dispatch(): void {
    if (this.data.length === 0) {
      this.event = "";
      return;
    }
    this.onMessage({
      id: this.id,
      event: this.event || "message",
      data: this.data.join("\n"),
      retry: this.retry,
    });
    this.data = [];
    this.event = "";
  }
}

/**
 * Turn one SSE message into a RunEvent. Accepts either a full RunEvent JSON in `data`
 * ({seq,type,data,ts}) or the bare event payload with the type in `event:` and seq in `id:`.
 */
export function toRunEvent(m: SseMessage): RunEvent | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(m.data);
  } catch {
    return null;
  }
  if (parsed && typeof parsed === "object" && "type" in parsed && "data" in parsed) {
    const e = parsed as RunEvent;
    const seq = typeof e.seq === "number" ? e.seq : Number(m.id);
    if (!Number.isFinite(seq)) return null;
    return { seq, type: e.type, data: (e.data ?? {}) as Record<string, unknown>, ts: e.ts ?? null };
  }
  const seq = Number(m.id);
  if (m.id === null || !Number.isFinite(seq)) return null;
  const data = parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : { value: parsed };
  return { seq, type: m.event, data, ts: null };
}

/** How long to wait for the server's end-of-stream after the terminal event before cancelling the response. */
const DRAIN_MS = 1500;

const TERMINAL_STATES = new Set(["completed", "failed", "cancelled"]);

export function isTerminal(e: RunEvent): boolean {
  if (e.type === "final" || e.type === "error") return true;
  return e.type === "state" && TERMINAL_STATES.has(String(e.data.state ?? e.data.status ?? ""));
}

/**
 * The events that end the follower for a run the API reports as terminal, or null while it is still going.
 * A failed run yields an `error` event with the run's code (backend codes such as `abandoned`, `timed_out`).
 */
export function terminalEventsFor(run: Pick<Run, "status" | "error" | "output">): TerminalEvent[] | null {
  if (!TERMINAL_STATES.has(run.status)) return null;
  if (run.status === "failed") {
    const e = run.error;
    const error = typeof e === "string" ? { code: "run_failed", message: e } : { code: e?.code ?? "run_failed", message: e?.message ?? "" };
    return [{ type: "error", data: { error }, ts: null }];
  }
  return [{ type: "final", data: { status: run.status, output: run.output ?? null }, ts: null }];
}

/** Drops anything at or below the highest seq already delivered: replays after resume never duplicate. */
export class SeqGate {
  lastSeq = -1;
  accept(e: RunEvent): boolean {
    if (e.seq <= this.lastSeq) return false;
    this.lastSeq = e.seq;
    return true;
  }
}

export class FatalStreamError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

/** The stream could not be (re)connected for too long; the run may still be going. The UI offers a manual retry. */
export class LostConnectionError extends Error {
  readonly code = "lost_connection";
  constructor(message = "events stream: lost connection") {
    super(message);
    this.name = "LostConnectionError";
  }
}

/** A terminal event to deliver when the API says the run already ended (seq is assigned by the follower). */
export type TerminalEvent = Omit<RunEvent, "seq">;

export interface StreamOptions {
  url: string;
  /** Extra request headers (none needed for auth: the session cookie goes with `credentials`). */
  headers?: Record<string, string>;
  /** Defaults to "include": the API's session cookie is sent cross-origin in dev and same-origin in production. */
  credentials?: RequestCredentials;
  fetchImpl: typeof fetch;
  onEvent: (e: RunEvent) => void;
  /** Called with the attempt number before each reconnect, and with 0 once a connection is open. */
  onConnection?: (state: "open" | "reconnecting", attempt: number) => void;
  signal: AbortSignal;
  /** Resume after this seq (e.g. -1 to replay everything). */
  afterSeq?: number;
  /**
   * Asks the API whether the run already ended. Returns the terminal events to deliver (e.g. a synthesized `error`
   * for a run the backend marked failed without writing one to the event log), or null while it is still running
   * or when the status is unknown. Called when the stream closes or fails without a terminal event, and while a
   * connection is open but idle.
   */
  checkStatus?: () => Promise<TerminalEvent[] | null>;
  /** Give up (LostConnectionError) after this long without any new event. */
  giveUpAfterMs?: number;
  /** While connected, check the run status after this long without an event. 0 disables. */
  idleCheckMs?: number;
  maxAttempts?: number;
  baseDelayMs?: number;
  maxDelayMs?: number;
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
  now?: () => number;
}

export function backoffDelay(attempt: number, base = 500, max = 8000, rand = Math.random): number {
  const exp = Math.min(max, base * 2 ** Math.max(0, attempt - 1));
  return Math.round(exp / 2 + rand() * (exp / 2)); // "equal jitter"
}

const defaultSleep = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const t = setTimeout(resolve, ms);
    signal.addEventListener(
      "abort",
      () => {
        clearTimeout(t);
        reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
      },
      { once: true },
    );
  });

/**
 * Follow a run's event stream until a terminal event, resuming with Last-Event-ID after drops.
 * When the stream ends without a terminal event, the run status is checked (`checkStatus`) so a run that ended
 * out of band stops the follower instead of reconnecting forever. Reconnects back off exponentially (a server
 * `retry:` hint only raises the delay) and give up with LostConnectionError after `giveUpAfterMs` without progress
 * or `maxAttempts` consecutive failures. Resolves when the run is terminal (or the signal aborts); rejects on 4xx.
 */
export async function followRunEvents(opts: StreamOptions): Promise<void> {
  const {
    url,
    headers = {},
    credentials = "include",
    fetchImpl,
    onEvent,
    onConnection,
    signal,
    checkStatus,
    giveUpAfterMs = 120_000,
    idleCheckMs = 45_000,
    maxAttempts = 12,
    baseDelayMs = 1000,
    maxDelayMs = 30_000,
    sleep = defaultSleep,
    now = Date.now,
  } = opts;
  const gate = new SeqGate();
  gate.lastSeq = opts.afterSeq ?? -1;
  let done = false;
  let sawTerminalState = false;
  let attempt = 0;
  let retryHint: number | null = null;
  let lastProgress = now();

  const ended = async (): Promise<TerminalEvent[] | null> => {
    if (!checkStatus) return null;
    try {
      return await checkStatus();
    } catch {
      return null; // status unknown: keep following
    }
  };
  const deliver = (evs: TerminalEvent[]) => {
    for (const e of evs) {
      const ev = { ...e, seq: gate.lastSeq + 1 } as RunEvent;
      gate.accept(ev);
      onEvent(ev);
    }
  };

  while (!done && !signal.aborted) {
    const conn = new AbortController();
    const onAbort = () => conn.abort();
    signal.addEventListener("abort", onAbort, { once: true });
    let idle: ReturnType<typeof setTimeout> | undefined;
    let endedOutOfBand: TerminalEvent[] | null = null;
    const armIdle = () => {
      clearTimeout(idle);
      if (!checkStatus || idleCheckMs <= 0) return;
      idle = setTimeout(async () => {
        const t = await ended();
        if (t && !done) {
          endedOutOfBand = t;
          conn.abort();
        } else if (!conn.signal.aborted) armIdle();
      }, idleCheckMs);
    };
    try {
      const h: Record<string, string> = { ...headers, Accept: "text/event-stream" };
      if (gate.lastSeq >= 0) h["Last-Event-ID"] = String(gate.lastSeq);
      const res = await fetchImpl(url, { headers: h, signal: conn.signal, cache: "no-store", credentials });
      if (!res.ok || !res.body) {
        if (res.status >= 400 && res.status < 500 && res.status !== 408 && res.status !== 429) {
          throw new FatalStreamError(`events stream: HTTP ${res.status}`, res.status);
        }
        throw new Error(`events stream: HTTP ${res.status}`);
      }
      onConnection?.("open", 0);
      armIdle();
      const parser = new SseParser((m) => {
        if (m.retry !== null) retryHint = m.retry;
        const e = toRunEvent(m);
        if (!e || !gate.accept(e)) return;
        attempt = 0; // progress resets the backoff
        lastProgress = now();
        armIdle();
        onEvent(e);
        if (isTerminal(e)) {
          if (e.type === "state") sawTerminalState = true;
          else done = true;
        }
      });
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      try {
        while (!done) {
          const { value, done: eof } = await reader.read();
          if (eof) break;
          parser.feed(value);
        }
        // The server ends the response right after the terminal event: read that end-of-stream (briefly) instead of
        // cancelling, so the request completes cleanly rather than being reset (a reset shows as a failed request,
        // e.g. net::ERR_QUIC_PROTOCOL_ERROR over HTTP/3).
        if (done) {
          const eof = await Promise.race([
            reader.read().then((r) => r.done, () => false),
            new Promise<boolean>((resolve) => setTimeout(() => resolve(false), DRAIN_MS)),
          ]);
          if (!eof) await reader.cancel().catch(() => {});
        }
      } finally {
        reader.releaseLock();
      }
      // A terminal `state` followed by EOF also ends the run (no `final` will come).
      if (done || sawTerminalState) return;
      // Stream closed before a terminal event: check the status, then reconnect.
    } catch (err) {
      if (signal.aborted) return;
      if (err instanceof FatalStreamError) throw err;
    } finally {
      clearTimeout(idle);
      signal.removeEventListener("abort", onAbort);
    }
    if (endedOutOfBand) return deliver(endedOutOfBand);
    const t = await ended();
    if (signal.aborted) return;
    if (t) return deliver(t);
    attempt++;
    if (attempt > maxAttempts || now() - lastProgress > giveUpAfterMs) throw new LostConnectionError();
    onConnection?.("reconnecting", attempt);
    const delay = Math.max(retryHint ?? 0, backoffDelay(attempt, baseDelayMs, maxDelayMs));
    try {
      await sleep(delay, signal);
    } catch {
      return; // aborted while waiting
    }
  }
}
