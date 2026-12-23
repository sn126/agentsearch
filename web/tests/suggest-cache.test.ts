// In-tab autocomplete refinement (lib/suggestCache.ts): filtering the last answer instead of asking again.
import { describe, expect, it } from "vitest";
import { KIND_CAP, SuggestStore } from "@/lib/suggestCache";
import type { Suggestion } from "@/lib/types";

const q = (text: string): Suggestion => ({ kind: "query", text });
const t = (text: string, n = 0): Suggestion => ({ kind: "title", text, doc_id: `files:${n}` });
const p = (text: string): Suggestion => ({ kind: "phrase", text });
const texts = (xs: Suggestion[] | undefined) => xs?.map((s) => s.text);

describe("SuggestStore.refine", () => {
  it("has nothing for a first keystroke or a backspace past every stored prefix", () => {
    const s = new SuggestStore();
    expect(s.refine("pla")).toBeNull();
    s.put("plat", { suggestions: [q("platform roadmap?")] });
    expect(s.refine("pla")).toBeNull();
  });

  it("answers a longer text from a list that was returned whole, with no request", () => {
    const s = new SuggestStore();
    s.put("plat", { suggestions: [q("platform roadmap?"), q("platinum tier?"), t("Platform roadmap 2026", 1), t("Plattling NDA", 2), p("platform")] });
    const r = s.refine("platfo");
    expect(texts(r?.items)).toEqual(["platform roadmap?", "Platform roadmap 2026", "platform"]);
    expect(r?.needFetch).toBe(false);
  });

  it("keeps a phrase only while the same word is being typed and it still extends the text", () => {
    const s = new SuggestStore();
    s.put("plat", { suggestions: [p("platform roadmap"), p("platinum")] });
    expect(texts(s.refine("platf")?.items)).toEqual(["platform roadmap"]);
    expect(texts(s.refine("platform")?.items)).toEqual(["platform roadmap"]);
    // a new word asks for different completions: shown filtered is empty, and the server must be asked
    const r = s.refine("platform ro");
    expect(r?.items).toEqual([]);
    expect(r?.needFetch).toBe(true);
  });

  it("filters titles by every typed word, including words added later", () => {
    const s = new SuggestStore();
    s.put("road", { suggestions: [t("Platform roadmap", 1), t("Road safety", 2)] });
    expect(texts(s.refine("road map")?.items)).toEqual(["Platform roadmap"]);
  });

  it("asks again when a kind was at the server's cap (items may be hidden)", () => {
    const s = new SuggestStore();
    const titles = Array.from({ length: KIND_CAP.title }, (_, i) => t(`Plan ${i}`, i));
    s.put("pl", { suggestions: titles });
    const r = s.refine("pla");
    expect(r?.items).toHaveLength(KIND_CAP.title); // repainted at once
    expect(r?.needFetch).toBe(true); // and reconciled
  });

  it("treats the empty prefetch as recent questions only", () => {
    const s = new SuggestStore();
    s.put("", { suggestions: [q("what is our churn?"), q("who owns the msa?")] });
    const r = s.refine("wh");
    expect(texts(r?.items)).toEqual(["what is our churn?", "who owns the msa?"]);
    expect(r?.needFetch).toBe(true); // titles and phrases are unknown
    expect(texts(s.refine("")?.items)).toHaveLength(2);
    expect(s.refine("")?.needFetch).toBe(false);
  });

  it("ignores case and spacing, and uses the longest stored prefix", () => {
    const s = new SuggestStore();
    s.put("pl", { suggestions: [q("plan a"), q("plan b")] });
    s.put("plan", { suggestions: [q("plan a")] });
    expect(texts(s.refine("  PLAN  ")?.items)).toEqual(["plan a"]);
  });

  it("expires entries and stays bounded", () => {
    let now = 0;
    const s = new SuggestStore(() => now);
    s.put("a", { suggestions: [q("ab")] });
    now = 31_000;
    expect(s.refine("ab")).toBeNull();
    for (let i = 0; i < 40; i++) s.put(`k${i}`, { suggestions: [] });
    expect(s.size).toBeLessThanOrEqual(16);
  });

  it("repaints a keystroke in well under 1 ms", () => {
    const s = new SuggestStore();
    const items = [q("platform roadmap?"), q("platform risks?"), q("platinum tier?"), ...Array.from({ length: 4 }, (_, i) => t(`Platform doc ${i}`, i)), p("platform"), p("platform roadmap")];
    s.put("pl", { suggestions: items });
    const typed = "platform roadmap review".split("");
    const N = 2000;
    const start = performance.now();
    for (let i = 0; i < N; i++) {
      let v = "pl";
      for (const c of typed) s.refine((v += c));
    }
    const per = (performance.now() - start) / (N * typed.length);
    expect(per).toBeLessThan(1);
  });
});
