// Pure parts of autocomplete (lib/useSuggest.ts, components/SuggestBox.tsx): key handling, match highlighting,
// phrase completion and what picking a suggestion does.

import type { Piece } from "./citations";
import { documentHref } from "./citations";
import type { Suggestion } from "./types";

/** Suggestions are offered only for short, single-line text. */
export const SUGGEST_MAX_CHARS = 120;
export const suggestable = (value: string) => value.length <= SUGGEST_MAX_CHARS && !value.includes("\n");

export interface ListState {
  open: boolean;
  /** Index of the active option, or -1 for none (focus stays in the text box). */
  active: number;
  count: number;
}

export interface KeyInput {
  key: string;
  shift?: boolean;
  alt?: boolean;
  ctrl?: boolean;
  meta?: boolean;
  composing?: boolean;
}

/** Whether the caret may leave the text upwards / downwards (first / last line of the text). */
export interface CaretEdges {
  up: boolean;
  down: boolean;
}

export type KeyResult =
  | { handled: false }
  | { handled: true; open: boolean; active: number }
  | { handled: true; select: number };

/** Caret position relative to hard line breaks: arrows only leave a multi-line text from its first or last line. */
export function caretEdges(value: string, caret: number): CaretEdges {
  return { up: !value.slice(0, caret).includes("\n"), down: !value.slice(caret).includes("\n") };
}

/**
 * The listbox key state machine. ArrowDown / ArrowUp move the active option (past either end back to the text box,
 * none active); Enter picks the active option; with none active Enter keeps its usual meaning (not handled);
 * Escape closes. Shift+Enter, modified keys and IME composition are never handled. A closed list with options
 * opens on ArrowDown.
 */
export function suggestKey(st: ListState, k: KeyInput, edges: CaretEdges = { up: true, down: true }): KeyResult {
  if (k.composing || k.ctrl || k.meta) return { handled: false };
  const n = st.count;
  switch (k.key) {
    case "ArrowDown":
      if (k.shift || !edges.down || n === 0) return { handled: false };
      if (!st.open) return { handled: true, open: true, active: k.alt ? -1 : 0 };
      return { handled: true, open: true, active: st.active >= n - 1 ? -1 : st.active + 1 };
    case "ArrowUp":
      if (k.shift || k.alt || !st.open || !edges.up || n === 0) return { handled: false };
      return { handled: true, open: true, active: st.active < 0 ? n - 1 : st.active - 1 };
    case "Enter":
      if (k.shift || k.alt || !st.open || st.active < 0 || st.active >= n) return { handled: false };
      return { handled: true, select: st.active };
    case "Escape":
      if (!st.open) return { handled: false };
      return { handled: true, open: false, active: -1 };
    default:
      return { handled: false };
  }
}

/**
 * Split a suggestion into pieces with the typed text marked: the whole typed text when it occurs (ignoring case),
 * else the word being typed. Marks the first occurrence only.
 */
export function matchPieces(text: string, typed: string): Piece[] {
  const lower = text.toLowerCase();
  const whole = typed.trim().toLowerCase();
  const word = currentWord(typed).toLowerCase();
  for (const needle of [whole, word]) {
    if (!needle) continue;
    const i = lower.indexOf(needle);
    if (i < 0) continue;
    const out: Piece[] = [];
    if (i > 0) out.push({ text: text.slice(0, i), mark: false });
    out.push({ text: text.slice(i, i + needle.length), mark: true });
    if (i + needle.length < text.length) out.push({ text: text.slice(i + needle.length), mark: false });
    return out;
  }
  return [{ text, mark: false }];
}

/** The word being typed: the text after the last whitespace ("" right after a space). */
export function currentWord(value: string): string {
  const m = /(\S*)$/.exec(value);
  return m ? m[1] : "";
}

/**
 * Complete the word being typed with `phrase`, then a space. When the phrase continues several typed words
 * ("platform road" + "platform roadmap"), those words are replaced too, so nothing is doubled.
 */
export function completePhrase(value: string, phrase: string): string {
  const p = phrase.toLowerCase();
  // Word starts, earliest first: the longest typed tail that the phrase begins with wins.
  for (const m of value.matchAll(/(?:^|\s)(?=\S)/g)) {
    const start = m.index + m[0].length;
    const tail = value.slice(start).toLowerCase();
    if (tail && p.startsWith(tail)) return value.slice(0, start) + phrase + " ";
  }
  const word = currentWord(value);
  return value.slice(0, value.length - word.length) + phrase + " ";
}

export type SuggestAction =
  | { kind: "submit"; text: string }
  | { kind: "open"; href: string; external: boolean }
  | { kind: "edit"; value: string };

/** What picking a suggestion does: a recent question is asked again, a title opens the document, a phrase completes the word. */
export function applySuggestion(s: Suggestion, value: string): SuggestAction {
  if (s.kind === "title" && (s.external_url || s.doc_id)) {
    return s.external_url ? { kind: "open", href: s.external_url, external: true } : { kind: "open", href: documentHref(s.doc_id!), external: false };
  }
  if (s.kind === "phrase") return { kind: "edit", value: completePhrase(value, s.text) };
  return { kind: "submit", text: s.text };
}

export const KIND_LABEL: Record<Suggestion["kind"], string> = { query: "Recent", title: "Document", phrase: "Phrase" };
