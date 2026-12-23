// Run failure wording, stream give-up / status check, markdown answers with chips.
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { CitedText } from "@/components/Citations";
import { closeOpenMarkdown } from "@/lib/markdown";
import { isKnownRunError, LOST_CONNECTION, runErrorInfo } from "@/lib/runErrors";
import { followRunEvents, LostConnectionError, terminalEventsFor } from "@/lib/sse";
import type { RunEvent } from "@/lib/types";
import { emptyStream, isRunDone, streamReducer } from "@/lib/useRunStream";

const sse = (evs: RunEvent[], extra = "") =>
  extra + evs.map((e) => `id: ${e.seq}\nevent: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`).join("");

/** Each call serves the next body (string) and then closes; `null` = network error. */
function server(bodies: (string | null)[]) {
  const seen: (string | null)[] = [];
  let i = 0;
  const fetchImpl = (async (_u: string, init?: RequestInit) => {
    seen.push(new Headers(init?.headers).get("Last-Event-ID"));
    const b = bodies[Math.min(i++, bodies.length - 1)];
    if (b === null) throw new TypeError("network down");
    return new Response(b, { status: 200, headers: { "Content-Type": "text/event-stream" } });
  }) as unknown as typeof fetch;
  return { fetchImpl, seen, calls: () => i };
}

describe("run error wording", () => {
  it("has a plain sentence per known code and a generic fallback, never the raw code", () => {
    for (const code of ["abandoned", "timed_out", "tool_failed", "refusal", "budget_exceeded", "run_failed", LOST_CONNECTION]) {
      expect(isKnownRunError(code)).toBe(true);
      expect(runErrorInfo(code).text).not.toContain(code);
      expect(runErrorInfo(code).text).toMatch(/^[A-Z].*\.$/);
    }
    expect(runErrorInfo("some_new_code")).toEqual(runErrorInfo("run_failed"));
    expect(runErrorInfo(null).retryable).toBe(true);
    expect(runErrorInfo("budget_exceeded").retryable).toBe(false);
  });
});

describe("terminalEventsFor", () => {
  it("maps a terminal run to the events that end the stream", () => {
    expect(terminalEventsFor({ status: "running" })).toBeNull();
    expect(terminalEventsFor({ status: "failed", error: { code: "abandoned", message: "x" } })).toEqual([
      { type: "error", data: { error: { code: "abandoned", message: "x" } }, ts: null },
    ]);
    expect(terminalEventsFor({ status: "failed", error: "boom" })?.[0].data).toEqual({ error: { code: "run_failed", message: "boom" } });
    expect(terminalEventsFor({ status: "completed", output: { answer: "a" } })?.[0]).toMatchObject({ type: "final", data: { status: "completed" } });
  });
});

describe("followRunEvents: terminal runs and giving up", () => {
  const running: RunEvent[] = [
    { seq: 0, type: "state", data: { state: "running" } },
    { seq: 1, type: "progress", data: { step: 1 } },
  ];

  it("stops once the API says the run failed, even though the stream never sent a terminal event", async () => {
    const { fetchImpl, calls } = server([sse(running)]);
    const got: RunEvent[] = [];
    let checks = 0;
    await followRunEvents({
      url: "u",
      headers: {},
      fetchImpl,
      onEvent: (e) => got.push(e),
      signal: new AbortController().signal,
      sleep: async () => {},
      checkStatus: async () => (++checks < 2 ? null : terminalEventsFor({ status: "failed", error: { code: "abandoned", message: "" } })),
    });
    expect(calls()).toBe(2); // one reconnect while still running, then the status check ends it
    expect(got.map((e) => [e.seq, e.type])).toEqual([
      [0, "state"],
      [1, "progress"],
      [2, "error"],
    ]);
    const v = got.reduce((s, e) => streamReducer(s, { runId: "r", t: "event", e }), emptyStream).view;
    expect(v.errorCode).toBe("abandoned");
    expect(isRunDone(v)).toBe(true);
  });

  it("backs off exponentially (a short server retry: hint does not shorten it) and gives up after the time bound", async () => {
    let t = 0;
    const delays: number[] = [];
    const { fetchImpl } = server([sse(running, "retry: 1000\n\n"), ""]);
    const err = await followRunEvents({
      url: "u",
      headers: {},
      fetchImpl,
      onEvent: () => {},
      signal: new AbortController().signal,
      checkStatus: async () => null,
      now: () => t,
      giveUpAfterMs: 60_000,
      maxAttempts: 100,
      sleep: async (ms) => {
        delays.push(ms);
        t += ms;
      },
    }).catch((e) => e);
    expect(err).toBeInstanceOf(LostConnectionError);
    expect(delays.length).toBeGreaterThan(2);
    expect(delays.length).toBeLessThan(10); // bounded, not a 1-3 s poll forever
    for (let i = 1; i < Math.min(delays.length, 5); i++) expect(delays[i]).toBeGreaterThanOrEqual(1000);
    expect(t).toBeLessThan(60_000 + 30_000);
  });

  it("checks the status while connected but idle, and stops a run that ended out of band", async () => {
    const enc = new TextEncoder();
    let aborted = false;
    const fetchImpl = (async (_u: string, init?: RequestInit) => {
      init?.signal?.addEventListener("abort", () => (aborted = true));
      // a stream that sends two events and then only keep-alives, forever
      const body = new ReadableStream<Uint8Array>({
        start(c) {
          c.enqueue(enc.encode(sse(running)));
          init?.signal?.addEventListener("abort", () => c.error(new DOMException("Aborted", "AbortError")));
        },
      });
      return new Response(body, { status: 200 });
    }) as unknown as typeof fetch;
    const got: RunEvent[] = [];
    await followRunEvents({
      url: "u",
      headers: {},
      fetchImpl,
      onEvent: (e) => got.push(e),
      signal: new AbortController().signal,
      idleCheckMs: 10,
      checkStatus: async () => terminalEventsFor({ status: "failed", error: { code: "timed_out", message: "" } }),
    });
    expect(aborted).toBe(true);
    expect(got.at(-1)).toMatchObject({ type: "error", data: { error: { code: "timed_out" } } });
  });
});

describe("stream view: lost connection", () => {
  it("is not done while lost, and a reconnect clears it; lastSeq tracks the resume point", () => {
    let s = streamReducer(emptyStream, { runId: "r", t: "event", e: { seq: 4, type: "delta", data: { text: "hi" } } });
    s = streamReducer(s, { runId: "r", t: "closed", error: "events stream: lost connection", lost: true });
    expect(s.view.lost).toBe(true);
    expect(s.view.error).toBeNull();
    expect(isRunDone(s.view)).toBe(false);
    expect(s.view.lastSeq).toBe(4);
    s = streamReducer(s, { runId: "r", t: "conn", state: "connecting" });
    expect(s.view.lost).toBe(false);
    expect(s.view.answer).toBe("hi");
  });
});

describe("markdown answers", () => {
  const lookup = { S1: { sid: "S1", doc_id: "d1", doc_version: 1, title: "Q3 report" } };
  const html = (text: string, live = false) => renderToStaticMarkup(createElement(CitedText, { text, lookup, live }));

  it("renders bold, nested lists and citation chips inside them", () => {
    const out = html('Intro [S1].\n\n**Revenue up [S1].**\n\n- **Renewals:** slipped [S1]\n  - nested **"Status: Sent,"** item\n- two');
    expect(out).toContain("<strong>Revenue up <button");
    expect(out).toMatch(/<ul>\s*<li><strong>Renewals:<\/strong> slipped <button[^>]*title="Q3 report"[^>]*>S1<\/button>/);
    expect(out).toContain("<ul>\n<li>nested <strong>&quot;Status: Sent,&quot;</strong> item</li>");
    expect(out).not.toContain("**");
    expect(out).not.toContain("[S1]");
  });

  it("does not render raw HTML or images, and links open safely", () => {
    const out = html('<script>alert(1)</script>\n\nx <img src=x onerror=alert(1)> y\n\n![pic](https://evil.example/p.png) [site](https://example.com) [bad](javascript:alert(1))');
    expect(out).not.toMatch(/<script|<img/); // raw HTML is shown as text at most, never as elements
    expect(out).toContain("[image: pic — https://evil.example/p.png]");
    // links are inert text with the full URL until the user clicks "Open link" (see injection.test.ts)
    expect(out).toContain("https://example.com/");
    expect(out).toContain("Open link");
    expect(out).not.toContain("href=");
    expect(out).not.toMatch(/href="\s*javascript:/i); // shown as text at most
  });

  it("keeps citation markers literal inside code", () => {
    expect(html("see `[S1]`")).toContain("<code>[S1]</code>");
  });

  it("smooths partial markdown while streaming", () => {
    expect(closeOpenMarkdown("a **bold")).toBe("a **bold**");
    expect(closeOpenMarkdown("a **bold** and **")).toBe("a **bold** and ");
    expect(closeOpenMarkdown("cite [S")).toBe("cite ");
    expect(closeOpenMarkdown("cite [S1")).toBe("cite ");
    expect(closeOpenMarkdown("x `co")).toBe("x `co`");
    expect(closeOpenMarkdown("```\ncode")).toBe("```\ncode\n```");
    expect(closeOpenMarkdown("done **ok** [S1].")).toBe("done **ok** [S1].");
    expect(html("- **Renew", true)).toContain("<strong>Renew</strong>");
  });
});
