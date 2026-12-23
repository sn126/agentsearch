import { describe, expect, it } from "vitest";
import { syncErrorText } from "@/lib/connectors";
import { nextTier, TIER_HELP } from "@/lib/tiers";
import { composerScrollTarget } from "@/components/chat/ChatThread";
import { normaliseSession } from "@/lib/api";
import { visibleSessions } from "@/lib/sessions";
import type { SessionSummary } from "@/lib/types";

describe("sync errors in plain words", () => {
  it("maps a heartbeat timeout to an interruption", () => {
    expect(syncErrorText("activity Heartbeat timeout")).toMatch(/interrupted \(the service restarted\)/);
  });
  it("maps a Drive client error to a refusal by Google Drive", () => {
    const raw = "connector gdrive read exited 1: pdf skip unsupported type application/pdf: x HTTPStatusError: Client error '403 Forbidden'";
    expect(syncErrorText(raw, "gdrive")).toMatch(/^Google Drive refused a request/);
  });
  it("maps network failures to couldn't reach", () => {
    expect(syncErrorText("httpx.ConnectError: [Errno -3] Temporary failure in name resolution", "gdrive")).toMatch(/^Couldn't reach Google Drive/);
  });
  it("never echoes the raw text", () => {
    expect(syncErrorText("weird thing")).not.toContain("weird");
    expect(syncErrorText("root_not_allowed")).toMatch(/approved root/);
  });
});

describe("continue with more sources", () => {
  it("steps up one tier and shows its ceiling", () => {
    expect(nextTier("base")).toBe("core");
    expect(nextTier("pro")).toBe("pro");
    expect(nextTier(undefined)).toBe("core");
    expect(TIER_HELP[nextTier("base")].cost).toBe("up to $1");
  });
  it("reads limit_reached and tier from the session", () => {
    const s = normaliseSession({
      id: "s", title: "", created_at: "", updated_at: "",
      messages: [{ role: "assistant", run_id: "r", content: "a", status: "completed", tier: "base", limit_reached: true }],
    } as never);
    expect(s.messages[0]).toMatchObject({ tier: "base", limit_reached: true });
  });
});

describe("chat auto-scroll", () => {
  it("never scrolls past the page", () => {
    expect(composerScrollTarget(5000, 0, 150, 800, 3000)).toBe(2200);
    expect(composerScrollTarget(400, 0, 150, 800, 3000)).toBe(0);
    expect(composerScrollTarget(700, 1000, 150, 800, 3000)).toBe(1066);
    // content shorter than the window, and a window left scrolled past it: back to the top
    expect(composerScrollTarget(300, 900, 150, 800, 700)).toBe(0);
  });
});

describe("empty sessions", () => {
  const H = 3_600_000;
  const now = Date.parse("2026-12-17T12:00:00Z");
  const s = (id: string, ageMs: number, count: number, preview = ""): SessionSummary => ({
    id,
    title: "",
    updated_at: new Date(now - ageMs).toISOString(),
    message_count: count,
    last_message_preview: preview,
  } as SessionSummary);

  it("hides empty sessions over an hour old, keeps fresh, used and selected ones", () => {
    const list = [s("fresh", H / 2, 0), s("old-empty", 2 * H, 0), s("old-used", 48 * H, 2), s("old-preview", 3 * H, 0, "hi"), s("picked", 5 * H, 0)];
    expect(visibleSessions(list, now, "picked").map((x) => x.id)).toEqual(["fresh", "old-used", "old-preview", "picked"]);
    expect(visibleSessions(list, now).map((x) => x.id)).toEqual(["fresh", "old-used", "old-preview"]);
  });
});
