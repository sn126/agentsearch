import { describe, expect, it } from "vitest";
import { backoffDelay, followRunEvents, LostConnectionError, SeqGate, SseParser, toRunEvent, type SseMessage } from "@/lib/sse";
import { applyEvent, emptyRunView } from "@/lib/useRunStream";
import type { RunEvent } from "@/lib/types";

const frame = (seq: number, type: string, data: object) =>
  `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, type, data })}\n\n`;

describe("SseParser", () => {
  it("parses events split at arbitrary chunk boundaries, incl. CRLF split across chunks", () => {
    const text = ": hi\r\nid: 1\r\nevent: delta\r\ndata: {\"a\":1}\r\n\r\nid: 2\ndata: x\ndata: y\n\n";
    for (let size = 1; size <= text.length; size++) {
      const out: SseMessage[] = [];
      const p = new SseParser((m) => out.push(m));
      for (let i = 0; i < text.length; i += size) p.feed(text.slice(i, i + size));
      expect(out).toEqual([
        { id: "1", event: "delta", data: '{"a":1}', retry: null },
        { id: "2", event: "message", data: "x\ny", retry: null },
      ]);
    }
  });

  it("keeps last id across events, handles retry and fields without a value", () => {
    const out: SseMessage[] = [];
    const p = new SseParser((m) => out.push(m));
    p.feed("retry: 1500\nid: 7\ndata\n\nevent: x\n\ndata: z\n\n");
    expect(out).toEqual([
      { id: "7", event: "message", data: "", retry: 1500 },
      { id: "7", event: "message", data: "z", retry: 1500 },
    ]);
  });

  it("maps both RunEvent-in-data and bare payload framings", () => {
    expect(toRunEvent({ id: "3", event: "delta", data: '{"seq":3,"type":"delta","data":{"text":"a"}}', retry: null })).toMatchObject({
      seq: 3,
      type: "delta",
      data: { text: "a" },
    });
    expect(toRunEvent({ id: "4", event: "progress", data: '{"step":1}', retry: null })).toMatchObject({
      seq: 4,
      type: "progress",
      data: { step: 1 },
    });
    expect(toRunEvent({ id: null, event: "x", data: "{}", retry: null })).toBeNull();
  });
});

describe("SeqGate", () => {
  it("drops replays at or below the last delivered seq", () => {
    const g = new SeqGate();
    const ev = (seq: number): RunEvent => ({ seq, type: "delta", data: {} });
    expect([0, 1, 1, 0, 2, 2, 3].map((s) => g.accept(ev(s)))).toEqual([true, true, false, false, true, false, true]);
  });
});

describe("backoffDelay", () => {
  it("grows exponentially with jitter and caps", () => {
    expect(backoffDelay(1, 500, 8000, () => 0)).toBe(250);
    expect(backoffDelay(1, 500, 8000, () => 1)).toBe(500);
    expect(backoffDelay(4, 500, 8000, () => 1)).toBe(4000);
    expect(backoffDelay(20, 500, 8000, () => 1)).toBe(8000);
  });
});

/** A fake server holding a run's full event log; each connection can be cut after N frames. */
function fakeServer(events: RunEvent[], cuts: number[], overlap = 2) {
  const seen: (string | null)[] = [];
  const inits: RequestInit[] = [];
  let conn = 0;
  const fetchImpl = (async (_url: string, init?: RequestInit) => {
    const last = new Headers(init?.headers).get("Last-Event-ID");
    seen.push(last);
    inits.push(init ?? {});
    const cut = cuts[conn++] ?? Infinity;
    // Resume deliberately overlaps already-delivered events: the client must dedupe.
    const from = last === null ? 0 : Math.max(0, Number(last) + 1 - overlap);
    const body = events.slice(from, from + cut).map((e) => frame(e.seq, e.type, e.data)).join("");
    const bytes = new TextEncoder().encode(body);
    const chunks: Uint8Array[] = [];
    // Deliver in 7-byte chunks to split frames mid-line.
    for (let i = 0; i < bytes.length; i += 7) chunks.push(bytes.slice(i, i + 7));
    const reset = from + cut < events.length;
    const stream = new ReadableStream<Uint8Array>({
      // Pull-based, so a reset happens only after everything before it was read (like a real socket).
      pull(c) {
        const next = chunks.shift();
        if (next) c.enqueue(next);
        else if (reset) c.error(new TypeError("connection reset"));
        else c.close();
      },
    });
    return new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } });
  }) as unknown as typeof fetch;
  return { fetchImpl, seen, inits };
}

describe("followRunEvents", () => {
  const words = ["The ", "answer ", "is ", "42 ", "[S1]", "."];
  const events: RunEvent[] = [
    { seq: 0, type: "state", data: { state: "running" } },
    { seq: 1, type: "tool_call", data: { name: "search" } },
    ...words.map((w, i) => ({ seq: 2 + i, type: "delta", data: { text: w } })),
    { seq: 2 + words.length, type: "final", data: { status: "completed" } },
  ];

  it("resumes with Last-Event-ID after drops and never duplicates deltas", async () => {
    const { fetchImpl, seen, inits } = fakeServer(events, [4, 3, 1]);
    const got: RunEvent[] = [];
    await followRunEvents({
      url: "http://x/v1/runs/r/events",
      fetchImpl,
      onEvent: (e) => got.push(e),
      signal: new AbortController().signal,
      sleep: async () => {},
    });
    expect(got.map((e) => e.seq)).toEqual(events.map((e) => e.seq));
    const view = got.reduce(applyEvent, emptyRunView);
    expect(view.answer).toBe(words.join(""));
    expect(view.final?.data.status).toBe("completed");
    // First connect replays from 0; reconnects resume after the last seq seen.
    expect(seen).toEqual([null, "3", "4", "4"]);
    // Auth is the session cookie on every (re)connect, never an Authorization header.
    for (const i of inits) {
      expect(i.credentials).toBe("include");
      expect(new Headers(i.headers).has("Authorization")).toBe(false);
    }
  });

  it("does not retry on 4xx", async () => {
    const fetchImpl = (async () => new Response("{}", { status: 404 })) as unknown as typeof fetch;
    await expect(
      followRunEvents({ url: "u", headers: {}, fetchImpl, onEvent: () => {}, signal: new AbortController().signal, sleep: async () => {} }),
    ).rejects.toThrow(/404/);
  });

  it("gives up after maxAttempts consecutive failures without progress", async () => {
    let calls = 0;
    const fetchImpl = (async () => {
      calls++;
      throw new TypeError("network down");
    }) as unknown as typeof fetch;
    await expect(
      followRunEvents({ url: "u", headers: {}, fetchImpl, onEvent: () => {}, signal: new AbortController().signal, sleep: async () => {}, maxAttempts: 3 }),
    ).rejects.toThrow(LostConnectionError);
    expect(calls).toBe(4);
  });

  it("stops after a terminal state event when the server closes", async () => {
    const { fetchImpl, seen } = fakeServer(
      [
        { seq: 0, type: "state", data: { state: "running" } },
        { seq: 1, type: "state", data: { state: "cancelled" } },
      ],
      [],
    );
    await followRunEvents({ url: "u", headers: {}, fetchImpl, onEvent: () => {}, signal: new AbortController().signal, sleep: async () => {} });
    expect(seen).toEqual([null]);
  });
});

/** A response that sends `body`, then fails like a reset HTTP/3 stream (net::ERR_QUIC_PROTOCOL_ERROR) instead of closing. */
function resetAfter(body: string): Response {
  const chunks = [new TextEncoder().encode(body)];
  const stream = new ReadableStream<Uint8Array>({
    pull(c) {
      const next = chunks.shift();
      if (next) c.enqueue(next);
      else c.error(new TypeError("network error"));
    },
  });
  return new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

describe("followRunEvents over a stream that is reset", () => {
  const running = frame(0, "state", { state: "running" });
  const finalFrame = frame(1, "final", { status: "completed" });
  const opts = { url: "u", headers: {}, signal: new AbortController().signal, sleep: async () => {} };
  const completed = async () => [{ type: "final", data: { status: "completed", output: { answer: "42" } }, ts: null }];

  it("ends cleanly when the reset comes after the final event: no error, no reconnect", async () => {
    let calls = 0;
    const fetchImpl = (async () => (calls++, resetAfter(running + finalFrame))) as unknown as typeof fetch;
    const got: RunEvent[] = [];
    await followRunEvents({ ...opts, fetchImpl, onEvent: (e) => got.push(e) });
    expect(got.map((e) => e.type)).toEqual(["state", "final"]);
    expect(calls).toBe(1);
  });

  it("falls back to the run status when the stream is reset mid-run, and finishes without an error if it completed", async () => {
    let calls = 0;
    const fetchImpl = (async () => (calls++, resetAfter(running))) as unknown as typeof fetch;
    const got: RunEvent[] = [];
    await followRunEvents({ ...opts, fetchImpl, onEvent: (e) => got.push(e), checkStatus: completed });
    expect(got.map((e) => e.type)).toEqual(["state", "final"]);
    expect(calls).toBe(1); // the status answered; no reconnect needed
  });

  it("after a terminal state event and a reset, takes the final answer from the run status", async () => {
    const fetchImpl = (async () => resetAfter(frame(0, "state", { state: "completed" }))) as unknown as typeof fetch;
    const got: RunEvent[] = [];
    await followRunEvents({ ...opts, fetchImpl, onEvent: (e) => got.push(e), checkStatus: completed });
    expect(got.at(-1)?.type).toBe("final");
  });
});
