export type Segment = { kind: "text"; text: string } | { kind: "cite"; sid: string };

const CITE = /\[(S\d+)\]/g;

/** Split answer text into plain text and `[S1]` citation markers. */
export function splitCitations(text: string): Segment[] {
  const out: Segment[] = [];
  let last = 0;
  for (const m of text.matchAll(CITE)) {
    const i = m.index ?? 0;
    if (i > last) out.push({ kind: "text", text: text.slice(last, i) });
    out.push({ kind: "cite", sid: m[1] });
    last = i + m[0].length;
  }
  if (last < text.length) out.push({ kind: "text", text: text.slice(last) });
  return out;
}

/** What to call a source: "Drive · Project plan" / "Files · roadmap.md"; never the internal id or a path. */
export function sourceTitle(s: { label?: string | null; title?: string | null }): string {
  return s.label || s.title || "Untitled document";
}

/** In-app viewer link; the cited excerpt travels in the URL fragment so it never reaches a server log. */
export function documentHref(docId: string, excerpt?: string | null): string {
  const frag = excerpt ? `#q=${encodeURIComponent(excerpt.slice(0, 1200))}` : "";
  return `/documents/${encodeURIComponent(docId)}${frag}`;
}

/** The excerpt from a viewer URL fragment (`#q=...`), or "". */
export function excerptFromHash(hash: string): string {
  const m = /^#?q=(.*)$/.exec(hash);
  if (!m) return "";
  try {
    return decodeURIComponent(m[1]);
  } catch {
    return "";
  }
}

export type Piece = { text: string; mark: boolean };

/**
 * Split `content` into plain and highlighted pieces. The excerpt is made of sentences joined by " … " (and may be
 * trimmed with "…"), so each part is searched for on its own, ignoring case and whitespace differences.
 */
export function highlightPieces(content: string, excerpt: string): Piece[] {
  const parts = excerptParts(excerpt);
  return piecesFor(content, parts);
}

/**
 * The searchable parts of an excerpt. A fact-layer excerpt ("Extracted: ...\nQuotes: "a" | "b"") is not document
 * text: its verbatim quotes are.
 */
function excerptParts(excerpt: string): string[] {
  const q = /(?:^|\n)Quotes: "([\s\S]*)$/.exec(excerpt);
  if (q) {
    // the excerpt may be cut at its length cap: a last quote without its closing mark is partial, so dropped
    const qs = q[1].split(/" \| "/);
    const last = qs.pop() ?? "";
    if (/"\s*$/.test(last)) qs.push(last.replace(/"\s*$/, ""));
    return qs.map((p) => p.trim()).filter((p) => p.length >= 8);
  }
  const raw = excerpt.split(/\s*(?:…|\.{3})\s*/);
  return raw.map((p) => p.trim()).filter((p) => p.length >= 8);
}

function piecesFor(content: string, parts: string[]): Piece[] {
  const ranges: [number, number][] = [];
  for (const part of parts) {
    const pat = part
      .split(/\s+/)
      .map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
      .join("\\s+");
    const m = new RegExp(pat, "i").exec(content);
    if (m) ranges.push([m.index, m.index + m[0].length]);
  }
  ranges.sort((a, b) => a[0] - b[0]);
  const merged: [number, number][] = [];
  for (const r of ranges) {
    const last = merged[merged.length - 1];
    if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1]);
    else merged.push([r[0], r[1]]);
  }
  const out: Piece[] = [];
  let at = 0;
  for (const [a, b] of merged) {
    if (a > at) out.push({ text: content.slice(at, a), mark: false });
    out.push({ text: content.slice(a, b), mark: true });
    at = b;
  }
  if (at < content.length) out.push({ text: content.slice(at), mark: false });
  return out.length ? out : [{ text: content, mark: false }];
}
