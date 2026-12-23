"use client";

import { SafeExternalLink } from "@/lib/safeMarkdown";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useRef, useState, type FormEvent } from "react";
import { SetupChecklist } from "@/components/SetupChecklist";
import { SuggestList } from "@/components/SuggestList";
import { ErrorNote, RequireKey, Segmented } from "@/components/ui";
import { api } from "@/lib/api";
import { documentHref, sourceTitle } from "@/lib/citations";
import { highlightTerms, parseQueries } from "@/lib/search";
import { applySuggestion } from "@/lib/suggest";
import { useSuggest } from "@/lib/useSuggest";
import { MODES, type Mode, type SearchResponse, type SearchResult } from "@/lib/types";

export default function SearchPage() {
  return (
    <RequireKey feature="search">
      <Search />
    </RequireKey>
  );
}

interface Shown {
  q: string;
  data: SearchResponse;
  /** The quick (fast-mode) pass is shown while the full pass is still running. */
  final: boolean;
}

function Search() {
  const [q, setQ] = useState("");
  const [advanced, setAdvanced] = useState(false);
  const [mode, setMode] = useState<Mode>("balanced");
  const [keywords, setKeywords] = useState("");
  const [shown, setShown] = useState<Shown | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const seq = useRef(0);
  const router = useRouter();
  const inputRef = useRef<HTMLInputElement>(null);
  const suggest = useSuggest({
    onPick: (s) => {
      const a = applySuggestion(s, q);
      if (a.kind === "submit") {
        setQ(a.text);
        void run(a.text);
      } else if (a.kind === "open") {
        if (a.external) window.open(a.href, "_blank", "noopener,noreferrer");
        else router.push(a.href);
      } else {
        setQ(a.value);
        inputRef.current?.focus();
        return a.value; // keep suggesting for the next word
      }
    },
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    void run(q);
  };

  const run = async (text: string) => {
    suggest.close();
    const objective = text.trim();
    const queries = advanced ? parseQueries(keywords) : [];
    if (!objective) return setFormError("Type what you are looking for.");
    if (queries.length > 5) return setFormError("At most 5 keyword queries.");
    setFormError(null);
    setError(null);
    setPending(true);
    const id = ++seq.current;
    const base = { objective, queries, max_results: 10 };
    // Two passes: a fast one (title and keyword matches) shown as soon as it lands, then the chosen mode replaces it.
    const full = api.search({ ...base, mode });
    if (mode !== "fast")
      api
        .search({ ...base, mode: "fast" })
        .then((data) => {
          if (seq.current === id) setShown((s) => (s && s.q === objective && s.final ? s : { q: objective, data, final: false }));
        })
        .catch(() => {});
    try {
      const data = await full;
      if (seq.current === id) setShown({ q: objective, data, final: true });
    } catch (err) {
      if (seq.current === id) setError(err);
    } finally {
      if (seq.current === id) setPending(false);
    }
  };

  return (
    <>
      <div className="mb-4">
        <SetupChecklist page="search" />
      </div>
      <h1 className="sr-only">Search</h1>
      <form onSubmit={submit} className="mb-5" noValidate role="search">
        <div className="flex gap-2">
          <label htmlFor="q" className="sr-only">
            Search your documents
          </label>
          <div className="relative flex-1">
            <input
              ref={inputRef}
              id="q"
              type="search"
              autoFocus
              autoComplete="off"
              className="input py-2 text-base"
              placeholder="Search your documents…"
              value={q}
              role="combobox"
              aria-expanded={suggest.open}
              aria-controls={suggest.listId}
              aria-autocomplete="list"
              aria-activedescendant={suggest.aria["aria-activedescendant"]}
              onChange={(e) => {
                setQ(e.target.value);
                suggest.onInput(e.target.value);
              }}
              onKeyDown={(e) => void suggest.onKeyDown(e)}
              onFocus={suggest.prefetch}
              onBlur={suggest.close}
              aria-invalid={!!formError}
            />
            <SuggestList s={suggest} label="Search suggestions" />
          </div>
          <button type="submit" className="btn btn-primary" disabled={pending && !shown}>
            Search
          </button>
        </div>
        {formError && (
          <p role="alert" className="mt-1 text-xs text-bad">
            {formError}
          </p>
        )}
        <details className="mt-2 text-sm" open={advanced} onToggle={(e) => setAdvanced(e.currentTarget.open)}>
          <summary className="cursor-pointer text-xs text-muted">Advanced</summary>
          <div className="mt-2 grid gap-3 md:grid-cols-[auto_1fr]">
            <Segmented legend="Mode" name="mode" options={MODES} value={mode} onChange={setMode} />
            <div>
              <label htmlFor="queries" className="label">
                Extra keyword queries <span className="font-normal">(optional, one per line, max 5)</span>
              </label>
              <textarea id="queries" rows={2} className="input font-mono text-xs" value={keywords} onChange={(e) => setKeywords(e.target.value)} />
            </div>
          </div>
        </details>
      </form>
      <ErrorNote error={error} />
      {pending && !shown && (
        <p role="status" className="text-sm text-muted">
          Searching…
        </p>
      )}
      {shown && <Results shown={shown} refining={pending} advanced={advanced} />}
    </>
  );
}

function Results({ shown, refining, advanced }: { shown: Shown; refining: boolean; advanced: boolean }) {
  const { data, q } = shown;
  return (
    <div className={advanced ? "grid gap-4 md:grid-cols-[1fr_14rem]" : ""}>
      <div>
        <p className="mb-2 text-xs text-muted" role="status">
          {data.results.length} result{data.results.length === 1 ? "" : "s"}
          {refining && " · refining…"}
        </p>
        <ol className="space-y-4" aria-label="Results">
          {data.results.length === 0 && !refining && <li className="text-sm text-muted">No documents you can read match this search.</li>}
          {data.results.map((r) => (
            <ResultItem key={`${r.doc_id}:${r.doc_version}`} r={r} q={q} advanced={advanced} />
          ))}
        </ol>
      </div>
      {advanced && <Diagnostics data={data} />}
    </div>
  );
}

function ResultItem({ r, q, advanced }: { r: SearchResult; q: string; advanced: boolean }) {
  const date = r.source_updated_at ? new Date(r.source_updated_at).toLocaleDateString() : null;
  const source = r.source_name || (r.source_kind === "gdrive" ? "Google Drive" : null);
  return (
    <li>
      <h2 className="text-base font-medium">
        <Link href={documentHref(r.doc_id, r.excerpt)} className="text-accent hover:underline">
          {highlightTerms(sourceTitle(r), q).map((p, i) => (p.mark ? <strong key={i}>{p.text}</strong> : <span key={i}>{p.text}</span>))}
        </Link>
      </h2>
      <div className="flex flex-wrap items-center gap-x-2 text-xs text-muted">
        {source && <span>{source}</span>}
        {source && date && <span aria-hidden>·</span>}
        {date && <span>updated {date}</span>}
        {r.external_url && (
          <>
            <span aria-hidden>·</span>
            <SafeExternalLink href={r.external_url}>Open in {r.source_kind === "gdrive" ? "Drive" : "source"}</SafeExternalLink>
          </>
        )}
        {advanced && (
          <span className="font-mono" title="Rerank / fusion score and document version">
            · {r.score.toFixed(3)} · v{r.doc_version}
          </span>
        )}
      </div>
      <p className="mt-1 line-clamp-3 text-sm">
        {highlightTerms(r.excerpt, q).map((p, i) => (p.mark ? <mark key={i} className="rounded-sm bg-accent/15 px-0.5 text-fg">{p.text}</mark> : <span key={i}>{p.text}</span>))}
      </p>
    </li>
  );
}

function Diagnostics({ data }: { data: SearchResponse }) {
  return (
    <aside aria-label="Diagnostics" className="card h-fit p-3 text-xs">
      <h2 className="mb-2 font-medium text-fg">Diagnostics</h2>
      <dl className="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1 font-mono">
        <dt className="text-muted">mode</dt>
        <dd>{data.mode}</dd>
        <dt className="text-muted">index</dt>
        <dd>{data.index_generation}</dd>
        {Object.entries(data.stats ?? {}).map(([k, v]) => (
          <Row key={k} k={k} v={String(v)} warn={v > 0} />
        ))}
      </dl>
      <h3 className="mb-1 mt-3 font-medium text-fg">timings (ms)</h3>
      <dl className="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1 font-mono">
        {Object.entries(data.timings_ms).map(([k, v]) => (
          <Row key={k} k={k} v={Number(v).toFixed(1)} />
        ))}
      </dl>
      <p className="mt-3 text-[11px] text-muted">acl_dropped / stale_dropped count candidates the index returned but Postgres rejected: a sign of index lag.</p>
    </aside>
  );
}

const Row = ({ k, v, warn }: { k: string; v: string; warn?: boolean }) => (
  <>
    <dt className="text-muted">{k}</dt>
    <dd className={`text-right ${warn ? "text-warn" : ""}`}>{v}</dd>
  </>
);
