"use client";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useId, useState, type ReactNode } from "react";
import type { AccessDocument, AccessPrincipal } from "@/lib/admin-types";
import { api } from "@/lib/api";

export function useDebounced<T>(value: T, ms = 250): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

/**
 * A search-as-you-type combobox (ARIA 1.2 pattern): type, arrow through the list, Enter or click to pick.
 * Once picked, the choice shows as a chip with a Change button.
 */
export function Picker<T>({
  id,
  label,
  placeholder,
  queryKey,
  search,
  itemKey,
  itemLabel,
  renderItem,
  value,
  onChange,
  freeText,
  hint,
}: {
  id: string;
  label: string;
  placeholder?: string;
  queryKey: string;
  search: (q: string, signal?: AbortSignal) => Promise<T[]>;
  itemKey: (t: T) => string;
  itemLabel: (t: T) => string;
  renderItem?: (t: T) => ReactNode;
  value: T | null;
  onChange: (v: T | null) => void;
  /** Turn typed text into a value when nothing in the list fits (e.g. an email address). */
  freeText?: (text: string) => T | null;
  hint?: ReactNode;
}) {
  const [text, setText] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const q = useDebounced(text.trim());
  const listId = useId();
  const results = useQuery({
    queryKey: ["admin", "pick", queryKey, q],
    queryFn: ({ signal }) => search(q, signal),
    enabled: open,
    staleTime: 30_000,
  });
  const items = results.data ?? [];
  const extra = freeText && text.trim() && !items.some((i) => itemKey(i) === text.trim()) ? freeText(text.trim()) : null;
  const options = extra ? [...items, extra] : items;
  const pick = (t: T) => {
    onChange(t);
    setText("");
    setOpen(false);
  };

  if (value)
    return (
      <div>
        <span className="label" id={`${id}-label`}>{label}</span>
        <div className="flex min-h-[34px] items-center gap-2 rounded-md border border-border bg-surface px-2.5 py-1" aria-labelledby={`${id}-label`}>
          <span className="min-w-0 flex-1 truncate text-sm" data-testid={`${id}-value`}>
            {renderItem ? renderItem(value) : itemLabel(value)}
          </span>
          <button type="button" className="text-xs text-accent underline" onClick={() => onChange(null)} aria-label={`Change ${label.toLowerCase()}`}>
            Change
          </button>
        </div>
      </div>
    );

  return (
    <div className="relative">
      <label htmlFor={id} className="label">{label}</label>
      <input
        id={id}
        className="input"
        role="combobox"
        aria-expanded={open && options.length > 0}
        aria-controls={listId}
        aria-autocomplete="list"
        aria-activedescendant={open && options[active] ? `${listId}-${active}` : undefined}
        autoComplete="off"
        placeholder={placeholder}
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          setOpen(true);
          setActive(0);
        }}
        onFocus={() => setOpen(true)}
        onBlur={() => setTimeout(() => setOpen(false), 150)}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown") {
            e.preventDefault();
            setOpen(true);
            setActive((a) => Math.min(options.length - 1, a + 1));
          } else if (e.key === "ArrowUp") {
            e.preventDefault();
            setActive((a) => Math.max(0, a - 1));
          } else if (e.key === "Enter") {
            if (open && options[active]) {
              e.preventDefault();
              pick(options[active]);
            }
          } else if (e.key === "Escape") {
            setOpen(false);
          }
        }}
      />
      {hint && <p className="mt-1 text-xs text-muted">{hint}</p>}
      {open && (
        <ul id={listId} role="listbox" aria-label={label} className="card absolute z-20 mt-1 max-h-72 w-full overflow-auto py-1 shadow-lg">
          {results.isPending && options.length === 0 && <li className="px-3 py-1.5 text-xs text-muted">Searching…</li>}
          {results.error && <li className="px-3 py-1.5 text-xs text-bad">{(results.error as Error).message}</li>}
          {!results.isPending && !results.error && options.length === 0 && (
            <li className="px-3 py-1.5 text-xs text-muted">{q ? `Nothing matches “${q}”.` : "Type to search."}</li>
          )}
          {options.map((o, i) => (
            <li
              key={`${itemKey(o)}-${i}`}
              id={`${listId}-${i}`}
              role="option"
              aria-selected={i === active}
              className={`cursor-pointer px-3 py-1.5 text-sm ${i === active ? "bg-surface" : ""}`}
              onMouseDown={(e) => e.preventDefault()}
              onMouseEnter={() => setActive(i)}
              onClick={() => pick(o)}
            >
              {o === extra ? <span>Use “{itemLabel(o)}”</span> : renderItem ? renderItem(o) : itemLabel(o)}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// ---------- the two pickers the console uses ----------

export const principalLabel = (p: Pick<AccessPrincipal, "display_name" | "key">) => p.display_name ?? p.key.replace(/^(user|group):/, "");

export function PersonPicker({ id, value, onChange, label = "Person" }: { id: string; value: AccessPrincipal | null; onChange: (v: AccessPrincipal | null) => void; label?: string }) {
  return (
    <Picker<AccessPrincipal>
      id={id}
      label={label}
      placeholder="Name or email"
      queryKey="principals-user"
      search={(q, signal) => api.accessPrincipals(q, "user", signal)}
      itemKey={(p) => p.key}
      itemLabel={(p) => p.key.replace(/^user:/, "")}
      renderItem={(p) => (
        <span className="flex items-center gap-2">
          <span className="truncate">{principalLabel(p)}</span>
          {p.display_name && <span className="truncate text-xs text-muted">{p.key.replace(/^user:/, "")}</span>}
          {p.state === "inactive" && <span className="chip">inactive</span>}
          {p.has_account === false && <span className="chip">no account</span>}
        </span>
      )}
      freeText={(t) => (/^[^\s@]+@[^\s@]+$/.test(t) ? { key: `user:${t.toLowerCase()}`, kind: "user", display_name: null } : null)}
      value={value}
      onChange={onChange}
    />
  );
}

export function DocumentPicker({
  id,
  value,
  onChange,
  label = "Document",
}: {
  id: string;
  value: AccessDocument | null;
  onChange: (v: AccessDocument | null) => void;
  label?: string;
}) {
  return (
    <Picker<AccessDocument>
      id={id}
      label={label}
      placeholder="Search by title"
      queryKey="documents"
      search={(q, signal) => api.accessDocuments(q, signal)}
      itemKey={(d) => d.doc_id}
      itemLabel={(d) => d.title ?? d.doc_id}
      renderItem={(d) => (
        <span className="flex items-center gap-2">
          <span className="truncate">{d.title ?? d.doc_id}</span>
          {d.connector_name && <span className="truncate text-xs text-muted">{d.connector_name}</span>}
          {d.deleted && <span className="chip">deleted</span>}
        </span>
      )}
      value={value}
      onChange={onChange}
    />
  );
}
