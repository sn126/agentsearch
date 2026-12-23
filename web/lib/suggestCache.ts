// In-tab refinement for autocomplete: a small memory-only store of recent /v1/suggest answers, so most keystrokes
// are answered by filtering the last result instead of a request. Never persisted (no localStorage, sessionStorage
// or IndexedDB); it dies with the tab, and with the hook that owns it.
//
// Why filtering is sound, per kind (backend/src/agentsearch/api/routers/suggest.py):
// - query: the caller's recent questions starting with the typed text. Typing more only removes items.
// - title: titles containing every typed word. Extending the text (even with new words) only removes items.
// - phrase: completions of the word being typed. Typing more of the same word only removes items; a new word
//   (whitespace added) asks for different completions, so phrases cannot be answered locally then.
// The server caps each kind (3 / 5 / 3). A kind under its cap was returned whole, so its filtered list is exact; a
// kind at its cap may have hidden items that would now qualify, so the filtered list is shown at once and the
// caller still reconciles with one request.

import type { Suggestion, SuggestResponse } from "./types";

/** Items per kind the server returns at most (merge() in the suggest router). */
export const KIND_CAP: Record<Suggestion["kind"], number> = { query: 3, title: 5, phrase: 3 };
/** Ask for this many so the server's own cut-off (default 8) never hides the per-kind lists. */
export const FETCH_LIMIT = 12;
/** Shown at most. */
export const SHOW_MAX = 8;

const MAX_ENTRIES = 16;
const TTL_MS = 30_000;

export const normalizeQuery = (s: string) => s.trim().replace(/\s+/g, " ").toLowerCase();

interface Entry {
  key: string;
  items: Suggestion[];
  at: number;
}

export interface Refined {
  items: Suggestion[];
  /** True when the in-memory answer may be incomplete: show it, but still ask the server. */
  needFetch: boolean;
}

function keep(s: Suggestion, v: string, words: string[], sameWord: boolean): boolean {
  const t = s.text.toLowerCase();
  switch (s.kind) {
    case "query":
      return t.startsWith(v);
    case "title":
      return words.every((w) => t.includes(w));
    case "phrase":
      return sameWord && t.startsWith(v) && t !== v;
  }
}

export class SuggestStore {
  private entries = new Map<string, Entry>();
  constructor(private readonly now: () => number = () => performance.now()) {}

  get size() {
    return this.entries.size;
  }

  clear() {
    this.entries.clear();
  }

  put(query: string, r: Pick<SuggestResponse, "suggestions">) {
    const key = normalizeQuery(query);
    this.entries.delete(key);
    this.entries.set(key, { key, items: r.suggestions, at: this.now() });
    if (this.entries.size > MAX_ENTRIES) this.entries.delete(this.entries.keys().next().value as string);
  }

  /**
   * Answer `value` from memory: the longest stored query that `value` extends (or equals), filtered. Null when
   * nothing fresh covers it (a backspace past every stored prefix, or the first keystroke), so the caller fetches.
   */
  refine(value: string): Refined | null {
    const v = normalizeQuery(value);
    const t = this.now();
    let best: Entry | undefined;
    for (const e of this.entries.values()) {
      if (t - e.at > TTL_MS) continue;
      if (v.startsWith(e.key) && (!best || e.key.length > best.key.length)) best = e;
    }
    if (!best) return null;
    if (best.key === v) return { items: best.items.slice(0, SHOW_MAX), needFetch: false };
    const tail = v.slice(best.key.length);
    const sameWord = !/\s/.test(tail) && best.key !== "";
    const words = v.split(" ").filter(Boolean);
    const items = best.items.filter((s) => keep(s, v, words, sameWord));
    const count = { query: 0, title: 0, phrase: 0 };
    for (const s of best.items) count[s.kind]++;
    let needFetch = false;
    for (const k of ["query", "title", "phrase"] as const) {
      if (best.key === "" && k !== "query") needFetch = true; // the empty query lists recent questions only
      else if (k === "phrase" && !sameWord) needFetch = true;
      else if (count[k] >= KIND_CAP[k]) needFetch = true;
    }
    return { items: items.slice(0, SHOW_MAX), needFetch };
  }
}
