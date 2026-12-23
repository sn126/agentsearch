"use client";

import { useCallback, useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { api } from "./api";
import { caretEdges, suggestable, suggestKey } from "./suggest";
import { FETCH_LIMIT, SuggestStore } from "./suggestCache";
import type { Suggestion, SuggestResponse } from "./types";

export interface UseSuggestOptions {
  /** Called with the picked suggestion; the list is already closed. Return the new text to keep suggesting for it. */
  onPick: (s: Suggestion) => string | void;
  /** No suggestions while true (e.g. a run is busy). */
  disabled?: boolean;
  debounceMs?: number;
  fetcher?: (q: string, signal: AbortSignal) => Promise<SuggestResponse>;
}

export type SuggestController = ReturnType<typeof useSuggest>;

/**
 * Autocomplete state for one text box: debounced fetch as the user types, the previous request aborted and any
 * stale response ignored, the active option and the key handling (lib/suggest.ts). Only typing (`onInput`) asks for
 * suggestions, so programmatic changes (a reset after submit) never open the list.
 */
export function useSuggest({ onPick, disabled = false, debounceMs = 120, fetcher = (q, signal) => api.suggest(q, signal, FETCH_LIMIT) }: UseSuggestOptions) {
  const listId = `${useId()}-suggest`;
  const [items, setItems] = useState<Suggestion[]>([]);
  const [isOpen, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  /** The text the shown items were fetched for (used to highlight the match). */
  const [typed, setTyped] = useState("");
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const inflight = useRef<AbortController | null>(null);
  const seq = useRef(0);
  /** Recent answers, memory only (lib/suggestCache.ts): most keystrokes are answered by filtering these. */
  const store = useRef<SuggestStore | null>(null);
  store.current ??= new SuggestStore();

  const cancel = useCallback(() => {
    clearTimeout(timer.current);
    inflight.current?.abort();
    inflight.current = null;
    seq.current++;
  }, []);
  useEffect(() => cancel, [cancel]);

  const close = useCallback(() => {
    cancel();
    setOpen(false);
    setActive(-1);
  }, [cancel]);

  /** Call on every user edit of the text. */
  const onInput = useCallback(
    (value: string) => {
      cancel();
      setActive(-1);
      if (disabled || !suggestable(value)) {
        setOpen(false);
        return;
      }
      const my = seq.current;
      const local = store.current?.refine(value);
      if (local) {
        // answered from memory: repaint now, and ask the server only when a kind may be incomplete
        setItems(local.items);
        setTyped(value);
        setOpen(local.items.length > 0);
        if (!local.needFetch) return;
      }
      timer.current = setTimeout(() => {
        const ctl = new AbortController();
        inflight.current = ctl;
        fetcher(value.trim(), ctl.signal).then(
          (r) => {
            if (seq.current !== my) return; // a newer keystroke superseded this request
            inflight.current = null;
            store.current?.put(value, r);
            setItems(r.suggestions);
            setTyped(value);
            setOpen(r.suggestions.length > 0);
          },
          () => {
            if (seq.current !== my) return;
            inflight.current = null;
            setOpen(false); // suggestions are best effort: never an error in the box
          },
        );
      }, debounceMs);
    },
    [cancel, debounceMs, disabled, fetcher],
  );

  /** On focus: load the user's recent questions into memory so the first keystrokes need no request. */
  const prefetch = useCallback(() => {
    const st = store.current;
    if (!st || disabled || st.refine("")) return;
    fetcher("", new AbortController().signal).then(
      (r) => st.put("", r),
      () => {}, // best effort
    );
  }, [disabled, fetcher]);

  const open = isOpen && !disabled && items.length > 0;

  const pick = useCallback(
    (i: number) => {
      const s = items[i];
      close();
      const next = s ? onPick(s) : undefined;
      if (typeof next === "string") onInput(next);
    },
    [close, items, onInput, onPick],
  );

  /** Key handler for the text box; returns true when the key was used by the list (default prevented). */
  const onKeyDown = useCallback(
    (e: KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>): boolean => {
      if (disabled) return false;
      const el = e.currentTarget;
      const edges = caretEdges(el.value, el.selectionStart ?? el.value.length);
      const plainDown = e.key === "ArrowDown" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.nativeEvent.isComposing;
      if (!open && plainDown && edges.down && typed !== el.value && suggestable(el.value)) {
        // The kept items belong to other text: ask afresh (an empty box lists recent questions).
        e.preventDefault();
        onInput(el.value);
        return true;
      }
      const r = suggestKey(
        { open, active, count: items.length },
        { key: e.key, shift: e.shiftKey, alt: e.altKey, ctrl: e.ctrlKey, meta: e.metaKey, composing: e.nativeEvent.isComposing },
        edges,
      );
      if (!r.handled) return false;
      e.preventDefault();
      if ("select" in r) pick(r.select);
      else {
        if (!r.open) cancel();
        setOpen(r.open);
        setActive(r.active);
      }
      return true;
    },
    [active, cancel, disabled, items.length, onInput, open, pick, typed],
  );

  const optionId = useCallback((i: number) => `${listId}-${i}`, [listId]);

  return {
    listId,
    items,
    open,
    active,
    typed,
    setActive,
    optionId,
    onInput,
    onKeyDown,
    prefetch,
    close,
    pick,
    /** ARIA wiring shared by the combobox input and the textarea variant. */
    aria: {
      "aria-autocomplete": "list" as const,
      "aria-controls": listId,
      "aria-activedescendant": open && active >= 0 ? `${listId}-${active}` : undefined,
    },
  };
}
