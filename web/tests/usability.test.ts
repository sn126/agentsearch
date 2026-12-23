// Usability pass from real-user testing: search box, research templates, history run errors, monitor badge.
import { describe, expect, it } from "vitest";
import { normaliseSession } from "@/lib/api";
import { unreadBadge } from "@/lib/monitors";
import { RESEARCH_TEMPLATES, templateSchemaText } from "@/lib/research";
import { runErrorInfo, runErrorText } from "@/lib/runErrors";
import { highlightTerms, parseQueries, queryTerms } from "@/lib/search";

describe("search highlighting", () => {
  it("marks query words, ignoring case and stop words", () => {
    expect(queryTerms("What is the travel policy?")).toEqual(["travel", "policy"]);
    const marked = highlightTerms("Travel Policy: travel by rail.", "travel policy").filter((p) => p.mark).map((p) => p.text);
    expect(marked).toEqual(["Travel", "Policy", "travel"]);
    expect(highlightTerms("abc", "")).toEqual([{ text: "abc", mark: false }]);
    expect(highlightTerms("a (b) c", "(b)")).toEqual([{ text: "a (b) c", mark: false }]);
    expect(parseQueries(" a \n\n b ")).toEqual(["a", "b"]);
  });
});

describe("run error text", () => {
  it("prefers the mapped sentence, then the API message, then the generic one", () => {
    expect(runErrorText("abandoned", "The run stopped unexpectedly and was closed.").text).toBe(runErrorInfo("abandoned").text);
    expect(runErrorText("brand_new", "The index is being rebuilt.").text).toBe("The index is being rebuilt.");
    expect(runErrorText("brand_new", "brand_new").text).toBe(runErrorInfo(null).text);
    expect(runErrorText(undefined, "").text).toBe(runErrorInfo(null).text);
    // the per-run tier limit is not the workspace budget: its own sentence, no "ask an admin" budget wording
    const lim = runErrorText("run_limit_reached", "x");
    expect(lim.text).toMatch(/higher tier/);
    expect(lim.text).not.toBe(runErrorInfo("budget_exhausted").text);
    expect(lim.retryable).toBe(false);
  });

  it("keeps the error of failed runs read back from session history", () => {
    const s = normaliseSession({
      id: "s1",
      title: "t",
      created_at: "2026-12-01T00:00:00Z",
      active_run_id: null,
      messages: [
        { role: "user", run_id: "r1", content: "q" },
        { role: "assistant", run_id: "r1", status: "failed", content: null, error: { code: "abandoned", message: "x y" } },
      ],
    } as never);
    expect(s.messages[1].error).toEqual({ code: "abandoned", message: "x y" });
  });
});

describe("research templates", () => {
  it("each template is a valid object schema with an example task", () => {
    expect(RESEARCH_TEMPLATES.map((t) => t.id)).toEqual(["compare", "contracts", "timeline", "custom"]);
    for (const t of RESEARCH_TEMPLATES) {
      const s = JSON.parse(templateSchemaText(t));
      expect(s.type).toBe("object");
      expect(Object.keys(s.properties).length).toBeGreaterThan(0);
      expect(t.example.length).toBeGreaterThan(10);
    }
  });
});

describe("monitor unread badge", () => {
  it("hides at zero and caps at 99+", () => {
    expect(unreadBadge(0)).toBeNull();
    expect(unreadBadge(undefined)).toBeNull();
    expect(unreadBadge(3)).toBe("3");
    expect(unreadBadge(120)).toBe("99+");
  });
});
