"use client";

import { useEffect, useRef, type ReactNode } from "react";
import { KIND_LABEL, matchPieces } from "@/lib/suggest";
import type { Suggestion } from "@/lib/types";
import type { SuggestController } from "@/lib/useSuggest";

const ICON: Record<Suggestion["kind"], ReactNode> = {
  // clock: a question you asked before
  query: (
    <>
      <circle cx="8" cy="8" r="5.5" />
      <path d="M8 5v3l2 1.5" />
    </>
  ),
  // page with a folded corner
  title: (
    <>
      <path d="M4.5 2.5h4.5l2.5 2.5v8.5h-7z" />
      <path d="M9 2.5V5h2.5M6.5 8h3M6.5 10.5h3" />
    </>
  ),
  // text cursor: completes the word being typed
  phrase: <path d="M3 4.5h10M3 8h6M3 11.5h8" />,
};

/**
 * The suggestion listbox for a text box driven by `useSuggest`. Always rendered (hidden when closed) so the box's
 * `aria-controls` points at it. Options take no focus: mouse down is prevented so the box keeps focus and its blur
 * does not close the list before the click lands.
 */
export function SuggestList({ s, placement = "below", label = "Suggestions" }: { s: SuggestController; placement?: "above" | "below"; label?: string }) {
  const listRef = useRef<HTMLUListElement>(null);
  // keep the active option in view when moving with the keyboard
  useEffect(() => {
    if (s.active < 0) return;
    listRef.current?.querySelector<HTMLElement>(`[data-index="${s.active}"]`)?.scrollIntoView({ block: "nearest" });
  }, [s.active]);

  return (
    <ul
      ref={listRef}
      id={s.listId}
      role="listbox"
      aria-label={label}
      hidden={!s.open}
      className={`absolute inset-x-0 z-20 max-h-72 overflow-y-auto rounded-lg border border-border bg-raised py-1 shadow-lg ${
        placement === "above" ? "bottom-full mb-1" : "top-full mt-1"
      }`}
    >
      {s.items.map((it, i) => {
        const on = i === s.active;
        return (
          <li
            key={`${it.kind}:${it.doc_id ?? ""}:${it.text}`}
            id={s.optionId(i)}
            data-index={i}
            role="option"
            aria-selected={on}
            onMouseDown={(e) => e.preventDefault()}
            onMouseMove={() => !on && s.setActive(i)}
            onClick={() => s.pick(i)}
            className={`flex cursor-pointer items-center gap-2.5 px-3 py-1.5 text-sm ${on ? "bg-accent/10" : ""}`}
          >
            <svg
              aria-hidden
              viewBox="0 0 16 16"
              className="h-3.5 w-3.5 shrink-0 text-muted"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.4"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              {ICON[it.kind]}
            </svg>
            <span className="min-w-0 flex-1 truncate">
              {matchPieces(it.text, s.typed).map((p, j) =>
                p.mark ? (
                  <strong key={j} className="font-semibold">
                    {p.text}
                  </strong>
                ) : (
                  <span key={j}>{p.text}</span>
                ),
              )}
              {it.kind === "title" && it.source_kind === "gdrive" && <span className="sr-only"> (opens in Drive)</span>}
            </span>
            <span className="shrink-0 text-[11px] text-muted">{it.kind === "title" && it.source_kind === "gdrive" ? "Drive" : KIND_LABEL[it.kind]}</span>
          </li>
        );
      })}
    </ul>
  );
}
