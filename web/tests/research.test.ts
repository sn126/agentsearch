import { describe, expect, it } from "vitest";
import { basisFor, flattenOutput } from "@/lib/research";
import { splitCitations } from "@/lib/citations";
import { normaliseBasis } from "@/lib/api";

describe("research helpers", () => {
  it("flattens with dotted paths and keeps redacted subtrees opaque", () => {
    const rows = flattenOutput({ a: "x", risks: ["r1", "r2"], sec: { redacted: true, reason: "access_changed" } });
    expect(rows.map((r) => [r.path, r.redacted])).toEqual([
      ["a", false],
      ["risks.0", false],
      ["risks.1", false],
      ["sec", true],
    ]);
    expect(rows.find((r) => r.path === "sec")?.value).toBeNull();
  });
  it("falls back to the nearest ancestor basis", () => {
    const b = normaliseBasis([{ field: "risks", citations: ["S1"], reasoning: "", confidence: "low" }]);
    expect(basisFor(b, "risks.1")?.confidence).toBe("low");
    expect(basisFor(b, "other")).toBeUndefined();
  });
  it("splits [Sn] markers", () => {
    expect(splitCitations("a [S1] b[S12].")).toEqual([
      { kind: "text", text: "a " },
      { kind: "cite", sid: "S1" },
      { kind: "text", text: " b" },
      { kind: "cite", sid: "S12" },
      { kind: "text", text: "." },
    ]);
  });
});
