"use client";

import { SafeExternalLink } from "@/lib/safeMarkdown";
import Link from "next/link";
import { useState } from "react";
import type { SourceInfo, SourceLookup } from "@/components/Citations";
import { documentHref } from "@/lib/citations";
import { highlightTerms } from "@/lib/search";

const sidNum = (sid: string) => Number(sid.replace(/\D/g, "")) || 0;

/** Sources worth listing, in S1..Sn order: never one hidden by redaction or without a document. */
export function listedSources(lookup: SourceLookup): SourceInfo[] {
  return Object.values(lookup)
    .filter((s) => s.excerpt !== null && s.doc_id)
    .sort((a, b) => sidNum(a.sid) - sidNum(b.sid));
}

const sourceName = (s: SourceInfo) => s.source_name || (s.source_kind === "gdrive" ? "Google Drive" : s.source_kind === "files" ? "Files" : null);

function Card({ s, q }: { s: SourceInfo; q: string }) {
  const title = s.title || s.label || "Untitled document";
  const name = sourceName(s);
  const titleText = highlightTerms(title, q).map((p, i) => (p.mark ? <strong key={i} className="font-semibold">{p.text}</strong> : <span key={i}>{p.text}</span>));
  const cls = "line-clamp-1 text-sm font-medium text-accent hover:underline";
  return (
    <li className="min-w-0 rounded-lg border border-border bg-raised px-3 py-2" aria-label={`${s.sid}: ${title}`}>
      <div className="flex items-center gap-1.5 text-[11px] text-muted">
        <span className="font-mono">{s.sid}</span>
        {name && (
          <>
            <span aria-hidden>·</span>
            <span className="truncate">{name}</span>
          </>
        )}
      </div>
      {s.external_url && !s.doc_id ? (
        <SafeExternalLink href={s.external_url} className={cls}>
          {titleText}
        </SafeExternalLink>
      ) : (
        <Link href={documentHref(s.doc_id, s.excerpt)} className={cls} title={title}>
          {titleText}
        </Link>
      )}
      {s.excerpt && (
        <p className="mt-0.5 line-clamp-2 text-xs leading-snug text-muted">
          {highlightTerms(s.excerpt, q).map((p, i) =>
            p.mark ? (
              <mark key={i} className="rounded-sm bg-accent/15 px-0.5 text-fg">
                {p.text}
              </mark>
            ) : (
              <span key={i}>{p.text}</span>
            ),
          )}
        </p>
      )}
    </li>
  );
}

/**
 * The top sources of an answer as compact cards (title link, source, a two-line snippet with the question's words
 * highlighted). Shows the first row and a "more" toggle, so the answer stays close to the question.
 */
export function SourceCards({ sources, q, first = 3 }: { sources: SourceInfo[]; q: string; first?: number }) {
  const [all, setAll] = useState(false);
  if (!sources.length) return null;
  const shown = all ? sources : sources.slice(0, first);
  const more = sources.length - shown.length;
  return (
    <div>
      <ul className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3" aria-label="Sources">
        {shown.map((s) => (
          <Card key={s.sid} s={s} q={q} />
        ))}
      </ul>
      {(more > 0 || all) && sources.length > first && (
        <button type="button" className="mt-1.5 text-xs text-muted hover:text-fg" onClick={() => setAll((a) => !a)} aria-expanded={all}>
          {all ? "Show fewer sources" : `Show ${more} more source${more === 1 ? "" : "s"}`}
        </button>
      )}
    </div>
  );
}

/** Sources of a finished answer: open on the latest answer, collapsed on older ones. */
export function SourcesDisclosure({ sources, q, defaultOpen }: { sources: SourceInfo[]; q: string; defaultOpen: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  if (!sources.length) return null;
  return (
    <details className="mb-2" open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary className="cursor-pointer select-none text-xs text-muted hover:text-fg">
        {sources.length} source{sources.length === 1 ? "" : "s"}
      </summary>
      <div className="mt-1.5">{open && <SourceCards sources={sources} q={q} />}</div>
    </details>
  );
}
