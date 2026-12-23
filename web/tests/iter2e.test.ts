import { beforeAll, describe, expect, it, vi } from "vitest";
import { documentHref, excerptFromHash, highlightPieces, sourceTitle } from "@/lib/citations";
import { canDismiss, exampleQuestion, onboardingSteps, showChecklist } from "@/lib/onboarding";
import { tierLine } from "@/lib/tiers";
import type { Onboarding } from "@/lib/types";

const ob = (o: Partial<Onboarding> = {}): Onboarding => ({
  has_connector: true,
  has_documents: true,
  first_sync_status: "completed",
  members: 1,
  role: "admin",
  dismissed: false,
  has_asked: false,
  documents: 5,
  sample_titles: ["Project plan"],
  ...o,
});

beforeAll(() => {
  const store = new Map<string, string>();
  vi.stubGlobal("window", {
    localStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => store.set(k, v), removeItem: (k: string) => store.delete(k) },
  });
  vi.stubEnv("NEXT_PUBLIC_MOCK", "1");
  vi.resetModules();
});

describe("citations show names, never ids", () => {
  it("names a source by its label, then its title, never the internal id", () => {
    expect(sourceTitle({ label: "Drive · Project plan", title: "Project plan" })).toBe("Drive · Project plan");
    expect(sourceTitle({ title: "roadmap.md" })).toBe("roadmap.md");
    expect(sourceTitle({})).toBe("Untitled document");
  });

  it("links to the in-app viewer with the excerpt in the fragment, and reads it back", () => {
    const href = documentHref("c0ffee:secret/roadmap.md", "Revenue grew 12% … margin held.");
    expect(href.startsWith("/documents/c0ffee%3Asecret%2Froadmap.md#q=")).toBe(true);
    expect(excerptFromHash(href.slice(href.indexOf("#")))).toBe("Revenue grew 12% … margin held.");
    expect(documentHref("a:b")).toBe("/documents/a%3Ab");
    expect(excerptFromHash("#other")).toBe("");
    expect(excerptFromHash("#q=%E0%A4%A")).toBe("");
  });

  it("highlights each part of an excerpt, ignoring case and whitespace, and tolerates a missing passage", () => {
    const content = "Intro line.\nQuarterly revenue reached $4.2M in Q3, up 18%.\n\nOther text.\nGross margin held at 71%.\nEnd.";
    const pieces = highlightPieces(content, "quarterly  revenue reached $4.2M in Q3, up 18% … Gross margin held at 71%.");
    expect(pieces.filter((p) => p.mark).map((p) => p.text)).toEqual(["Quarterly revenue reached $4.2M in Q3, up 18%", "Gross margin held at 71%."]);
    expect(pieces.map((p) => p.text).join("")).toBe(content);
    expect(highlightPieces(content, "nothing like it appears here")).toEqual([{ text: content, mark: false }]);
    expect(highlightPieces(content, "")).toEqual([{ text: content, mark: false }]);
  });
});

describe("first-run checklist", () => {
  it("shows while there is no connector or no documents, and until dismissed", () => {
    expect(showChecklist(ob({ has_connector: false, has_documents: false, dismissed: true }))).toBe(true);
    expect(showChecklist(ob({ has_documents: false, dismissed: true }))).toBe(true);
    expect(showChecklist(ob({ dismissed: false }))).toBe(true);
    expect(showChecklist(ob({ dismissed: true }))).toBe(false);
    expect(showChecklist(ob({ dismissed: false }), true)).toBe(false); // dismissed in this browser
    expect(showChecklist(ob({ has_documents: false }), true)).toBe(true);
  });

  it("can be dismissed only once connected, synced and a first question was asked", () => {
    expect(canDismiss(ob())).toBe(false);
    expect(canDismiss(ob({ has_asked: true }))).toBe(true);
    expect(canDismiss(ob({ has_asked: true, first_sync_status: "running" }))).toBe(false);
    expect(canDismiss(ob({ has_asked: true, has_documents: false }))).toBe(false);
  });

  it("hides the invite step from members and tracks it for admins", () => {
    const m = onboardingSteps(ob({ role: "member" })).find((s) => s.id === "invite");
    expect(m?.hidden).toBe(true);
    expect(onboardingSteps(ob({ members: 3 })).find((s) => s.id === "invite")).toMatchObject({ done: true, hidden: false });
  });

  it("suggests a generic first question, never a raw document title", () => {
    expect(exampleQuestion(["", " Project plan "])).toBe("What are our most recent documents about, and what do they decide?");
    expect(exampleQuestion(["SubjectVerbObjectTime", "Globex mutual NDA"])).toBe("What are our most recent contracts and who are they with?");
    expect(exampleQuestion(["Acme invoice 0042"])).toContain("invoices");
    expect(exampleQuestion([])).toBeNull();
  });
});

describe("tier explanations", () => {
  it("states cost and depth for every tier", () => {
    expect(tierLine("lite")).toContain("$0.05");
    expect(tierLine("pro")).toMatch(/\$4.*64 sources/);
  });
});

describe("server-side chat history through the mock API", () => {
  async function apiAs(key: string) {
    await import("@/lib/auth");
    window.localStorage.setItem("agentsearch.mock.cookie", key);
    return (await import("@/lib/api")).api;
  }

  it("lists, renames and deletes sessions on the server, and nothing is read from localStorage", async () => {
    const api = await apiAs("mock-admin");
    const created = await api.createSession();
    const page = await api.listChatSessions();
    expect(page.next_cursor).toBeNull();
    expect(page.sessions.map((s) => s.id)).toContain(created.id);
    expect(page.sessions[0].id).toBe(created.id); // newest first
    expect(window.localStorage.getItem("agentsearch.sessions")).toBeNull();
    expect(await api.renameChatSession(created.id, "Renamed")).toEqual({ id: created.id, title: "Renamed" });
    expect((await api.listChatSessions()).sessions.find((s) => s.id === created.id)?.title).toBe("Renamed");
    await api.deleteChatSession(created.id);
    expect((await api.listChatSessions()).sessions.map((s) => s.id)).not.toContain(created.id);
    await expect(api.getSession(created.id)).rejects.toMatchObject({ status: 404 });
  });

  it("returns readable source names for a stored answer and opens the document text", async () => {
    const api = await apiAs("mock-admin");
    const s = await api.getSession("sess-seed-1");
    const cits = s.messages.flatMap((m) => Object.values(m.basis ?? {}).flatMap((b) => b.citations)).filter((c) => c.excerpt !== null);
    expect(cits[0].label).toBe("Files · Q3 financial report");
    expect(JSON.stringify(s)).not.toContain("file://");
    const doc = await api.getDocument(cits[0].doc_id);
    expect(doc.label).toBe("Files · Q3 financial report");
    expect(doc.content).toContain("Quarterly revenue reached $4.2M");
    await expect(api.getDocument("nope")).rejects.toMatchObject({ status: 404 });
  });

  it("reports onboarding state and remembers the dismissal", async () => {
    const api = await apiAs("mock-fresh");
    expect(await api.onboarding()).toMatchObject({ has_connector: false, has_documents: false, first_sync_status: "none", dismissed: false });
    await api.dismissOnboarding();
    expect((await api.onboarding()).dismissed).toBe(true);
  });
});

describe("highlightPieces with a fact-layer excerpt", () => {
  it("highlights the verbatim quotes, not the summary", () => {
    const content = 'Key terms\nRenewal date: 2027-08-15\nAuto-renewal: Yes\nFee: $96,500 per year\n';
    const ex = 'Extracted: renewal_date: 2027-08-15; auto_renew: yes\nQuotes: "Renewal date: 2027-08-15" | "Auto-renewal: Yes"';
    const marked = highlightPieces(content, ex).filter((p) => p.mark).map((p) => p.text);
    expect(marked).toEqual(["Renewal date: 2027-08-15", "Auto-renewal: Yes"]);
  });
});

describe("highlightPieces with a truncated fact-layer excerpt", () => {
  it("drops the cut-off last quote", () => {
    const content = "Renewal date: 2027-08-15\nAuto-renewal: Yes\n";
    const ex = 'Extracted: x\nQuotes: "Renewal date: 2027-08-15" | "Auto-renewal: Y';
    expect(highlightPieces(content, ex).filter((p) => p.mark).map((p) => p.text)).toEqual(["Renewal date: 2027-08-15"]);
  });
});
