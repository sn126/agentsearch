"use client";

import Link from "next/link";
import { useId, useMemo, useState } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { documentHref, sourceTitle } from "@/lib/citations";
import { closeOpenMarkdown, remarkCitations } from "@/lib/markdown";
import type { Basis, Citation, Source } from "@/lib/types";
import { SafeExternalLink, safeMarkdownComponents, safeMarkdownProps } from "@/lib/safeMarkdown";
import { RedactedNotice } from "./ui";

export interface SourceInfo {
  sid: string;
  doc_id: string;
  doc_version: number;
  title?: string | null;
  label?: string | null;
  source_name?: string | null;
  source_kind?: string | null;
  external_url?: string | null;
  /** null = removed by redaction: never show text. undefined = not known. */
  excerpt?: string | null;
}
export type SourceLookup = Record<string, SourceInfo>;

/** Merge streamed/returned sources with basis citations. Redacted citations (excerpt null) win. */
export function buildLookup(sources: Source[] | Record<string, Source> | undefined, basis?: Basis | null): SourceLookup {
  const out: SourceLookup = {};
  for (const s of Object.values(sources ?? {})) out[s.sid] = { ...s, external_url: s.external_url ?? null };
  for (const fb of Object.values(basis ?? {}))
    for (const c of fb.citations as Citation[]) {
      const prev = out[c.sid];
      out[c.sid] = {
        ...prev,
        sid: c.sid,
        doc_id: c.doc_id || prev?.doc_id || "",
        doc_version: c.doc_version || prev?.doc_version || 0,
        title: c.title ?? prev?.title,
        label: c.label ?? prev?.label,
        source_name: c.source_name ?? prev?.source_name,
        source_kind: c.source_kind ?? prev?.source_kind,
        external_url: c.external_url ?? prev?.external_url,
        excerpt: c.excerpt === null ? null : (c.excerpt ?? prev?.excerpt),
      };
    }
  return out;
}

export function SourceCard({ s, onClose, id }: { s: SourceInfo; onClose?: () => void; id?: string }) {
  return (
    <div id={id} role="region" aria-label={`Source ${s.sid}`} className="card mt-2 p-3 text-sm">
      <div className="flex items-start gap-2">
        <span className="chip">{s.sid}</span>
        <div className="min-w-0 flex-1">
          <div className="font-medium" data-testid="source-name">
            {s.excerpt === null ? "Source hidden" : s.label || s.title ? sourceTitle(s) : "Unknown source"}
          </div>
          {s.source_name && s.excerpt !== null && <div className="truncate text-[11px] text-muted">from {s.source_name}</div>}
          {s.excerpt !== null && s.doc_id && (
            <div className="mt-1 flex gap-3 text-xs">
              <Link href={documentHref(s.doc_id, s.excerpt)} className="text-accent underline" data-testid="open-document">
                Open document
              </Link>
              {s.external_url && (
                <SafeExternalLink href={s.external_url}>Open in {s.source_kind === "gdrive" ? "Drive" : "source"}</SafeExternalLink>
              )}
            </div>
          )}
        </div>
        {onClose && (
          <button type="button" className="text-xs text-muted hover:text-fg" onClick={onClose} aria-label="Close source">
            Close
          </button>
        )}
      </div>
      <div className="mt-2">
        {s.excerpt === null ? (
          <RedactedNotice compact />
        ) : s.excerpt ? (
          <blockquote className="border-l-2 border-border pl-3 text-muted">{s.excerpt}</blockquote>
        ) : (
          <span className="text-xs text-muted">No excerpt available.</span>
        )}
      </div>
    </div>
  );
}

const REMARK_PLUGINS = [remarkGfm, remarkCitations];

/**
 * Answer text rendered as Markdown (no raw HTML, safe links, no images) with `[S1]` markers as chips, also inside
 * bold text, list items and tables. Clicking a chip opens the source below. `live` smooths partial markdown.
 */
export function CitedText({ text, lookup, live }: { text: string; lookup: SourceLookup; live?: boolean }) {
  const [open, setOpen] = useState<string | null>(null);
  const base = useId();
  const panelId = `${base}-src`;
  const components = useMemo<Components>(
    () => ({
      ...safeMarkdownComponents,
      cite: (props) => {
        const sid = String((props as Record<string, unknown>)["data-sid"] ?? "");
        return (
          <button
            type="button"
            onClick={() => setOpen((cur) => (cur === sid ? null : sid))}
            aria-expanded={open === sid}
            aria-controls={panelId}
            title={lookup[sid] ? sourceTitle(lookup[sid]) : sid}
            className={`mx-0.5 inline-flex translate-y-[-1px] items-center rounded border px-1 align-baseline font-mono text-[10.5px] font-normal not-italic leading-4 ${
              open === sid ? "border-accent bg-accent text-accent-fg" : "border-border bg-surface text-accent hover:border-accent"
            }`}
          >
            {sid}
          </button>
        );
      },
    }),
    [open, panelId, lookup],
  );
  const source = live ? closeOpenMarkdown(text) : text;
  return (
    <div>
      <div className="md leading-relaxed" aria-live={live ? "polite" : undefined} aria-busy={live || undefined}>
        <Markdown {...safeMarkdownProps} remarkPlugins={REMARK_PLUGINS} components={components}>
          {source}
        </Markdown>
      </div>
      {open && (
        <SourceCard
          id={panelId}
          s={lookup[open] ?? { sid: open, doc_id: "", doc_version: 0, title: "Source not in this run's trace" }}
          onClose={() => setOpen(null)}
        />
      )}
    </div>
  );
}

/** Chips for a citation list (research table). */
export function CitationList({ citations, lookup }: { citations: Citation[]; lookup: SourceLookup }) {
  const [open, setOpen] = useState<string | null>(null);
  const base = useId();
  if (!citations.length) return <span className="text-xs text-muted">none</span>;
  return (
    <div>
      <div className="flex flex-wrap gap-1">
        {citations.map((c) => (
          <button
            key={c.sid}
            type="button"
            aria-expanded={open === c.sid}
            aria-controls={`${base}-src`}
            onClick={() => setOpen(open === c.sid ? null : c.sid)}
            className={`rounded border px-1 font-mono text-[10.5px] ${
              open === c.sid ? "border-accent bg-accent text-accent-fg" : "border-border bg-surface text-accent"
            }`}
          >
            {c.sid}
          </button>
        ))}
      </div>
      {open && (
        <SourceCard
          id={`${base}-src`}
          s={{ ...lookup[open], ...citations.find((c) => c.sid === open)! }}
          onClose={() => setOpen(null)}
        />
      )}
    </div>
  );
}
