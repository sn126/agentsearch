import type { Piece } from "./citations";

const STOP = new Set(
  "the and for with from that this what which who whom whose when where why how are was were has have had our your their its about into over under than then them they you can does did not all any".split(
    " ",
  ),
);

/** Words of a search box query worth highlighting (3+ letters, no common stop words), longest first. */
export function queryTerms(q: string): string[] {
  const words = q.toLowerCase().match(/[\p{L}\p{N}][\p{L}\p{N}'-]*/gu) ?? [];
  return [...new Set(words.filter((w) => w.length >= 3 && !STOP.has(w)))].sort((a, b) => b.length - a.length);
}

const escape = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** Split `text` into pieces, marking whole-word-prefix matches of the query terms (case-insensitive). */
export function highlightTerms(text: string, q: string): Piece[] {
  const terms = queryTerms(q);
  if (!terms.length || !text) return [{ text, mark: false }];
  const re = new RegExp(`(?<![\\p{L}\\p{N}])(${terms.map(escape).join("|")})`, "giu");
  const out: Piece[] = [];
  let last = 0;
  for (const m of text.matchAll(re)) {
    if (m.index > last) out.push({ text: text.slice(last, m.index), mark: false });
    out.push({ text: m[0], mark: true });
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push({ text: text.slice(last), mark: false });
  return out;
}

/** Keyword queries from the Advanced box: one per line, blanks dropped. */
export const parseQueries = (s: string): string[] => s.split("\n").map((q) => q.trim()).filter(Boolean);
