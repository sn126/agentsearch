"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { ErrorNote, PageTitle, Section } from "@/components/ui";
import { docTypeLabel, fmtTime } from "@/lib/admin";
import type { CoverageReport, CoverageType } from "@/lib/admin-types";
import { api } from "@/lib/api";
import { relativeTime } from "@/lib/connectors";
import { Badge, Bar, DataTable, Empty, Loading, Th, Tile, Tiles } from "./bits";

export function CoverageScreen() {
  const q = useQuery({ queryKey: ["admin", "coverage"], queryFn: api.coverage });
  return (
    <>
      <PageTitle sub="What is indexed, what has been read into fact cards, and where reading failed.">Coverage</PageTitle>
      <ErrorNote error={q.error} />
      {q.isPending && <Loading />}
      {q.data && <CoverageView report={q.data} />}
    </>
  );
}

/** Status columns of the extraction table, in display order, with their bar colour. */
export const EXTRACTION_COLS: { key: keyof Omit<CoverageType, "doc_type" | "documents">; label: string; help: string; bar: string }[] = [
  { key: "ok", label: "Read", help: "Fact card is up to date", bar: "bg-ok" },
  { key: "pending", label: "Pending", help: "Queued for reading", bar: "bg-accent" },
  { key: "failed", label: "Failed", help: "Reading failed; see samples below", bar: "bg-bad" },
  { key: "stale", label: "Stale", help: "Document changed after its card was made", bar: "bg-warn" },
  { key: "missing", label: "Missing", help: "Never read", bar: "bg-warn/50" },
  { key: "skipped", label: "Skipped", help: "Not read on purpose (type has no fact schema)", bar: "bg-muted/50" },
  { key: "unclassified", label: "No type", help: "Type not decided yet", bar: "bg-muted/30" },
];

export function CoverageView({ report }: { report: CoverageReport }) {
  const f = report.facts;
  if (report.documents === 0)
    return (
      <Empty>
        Nothing is indexed yet. <Link href="/connectors" className="text-accent underline">Connect a source</Link> and run a sync; coverage fills in as documents arrive.
      </Empty>
    );
  return (
    <div className="space-y-8">
      <Tiles label="Totals">
        <Tile label="Documents" value={report.documents} />
        <Tile label="Facts" value={f.total} />
        <Tile label="Verified facts" value={f.verified} tone="ok" sub={f.total ? `${Math.round((f.verified / f.total) * 100)}% of facts` : undefined} />
        <Tile label="Unverified" value={f.unverified} tone={f.unverified ? "warn" : undefined} sub="no supporting quote found" />
        <Tile label="Disputed" value={f.disputed} tone={f.disputed ? "bad" : undefined} sub="sources disagree" />
      </Tiles>

      <Section title="Documents by connector and type" sub="Darker cells hold more documents.">
        <Matrix report={report} />
      </Section>

      <Section title="Fact extraction by type" sub="Each document type is read into a fact card. The bar shows where every document of that type stands.">
        <ExtractionTable types={report.types} />
      </Section>

      <div className="grid gap-8 lg:grid-cols-2">
        <Section title="Failed extractions" sub="Newest first, up to 20.">
          {report.failed.length === 0 ? (
            <Empty>No failed extractions.</Empty>
          ) : (
            <DataTable caption="Failed extractions" head={<><Th>Document</Th><Th>Error</Th></>}>
              {report.failed.map((d) => (
                <tr key={d.doc_id} className="border-t border-border align-top">
                  <td className="px-3 py-2">
                    <Link href={`/documents/${encodeURIComponent(d.doc_id)}`} className="text-accent hover:underline">{d.title ?? d.doc_id}</Link>
                    <div className="mt-0.5 flex items-center gap-1 text-xs text-muted">
                      <span className="chip">{docTypeLabel(d.doc_type)}</span>
                      <span title={fmtTime(d.updated_at)}>{relativeTime(d.updated_at)}</span>
                    </div>
                  </td>
                  <td className="px-3 py-2 text-xs text-bad">{d.error ?? "unknown error"}</td>
                </tr>
              ))}
            </DataTable>
          )}
        </Section>
        <Section title="Unverified facts" sub="Facts the reader could not tie to a quote in the document.">
          {report.unverified_samples.length === 0 ? (
            <Empty>Every extracted fact has a supporting quote.</Empty>
          ) : (
            <DataTable caption="Unverified fact samples" head={<><Th>Document</Th><Th>Field</Th><Th>Why</Th></>}>
              {report.unverified_samples.map((d) => (
                <tr key={`${d.doc_id}/${d.field}`} className="border-t border-border align-top">
                  <td className="px-3 py-2">
                    <Link href={`/documents/${encodeURIComponent(d.doc_id)}`} className="text-accent hover:underline">{d.title ?? d.doc_id}</Link>
                  </td>
                  <td className="px-3 py-2 font-mono text-xs">{d.field}</td>
                  <td className="px-3 py-2 text-xs text-muted">{d.reason ?? "no quote"}</td>
                </tr>
              ))}
            </DataTable>
          )}
        </Section>
      </div>

      <Section title="Search index" sub="The index serves search and chat. Stale or pending documents may answer from an older version.">
        <IndexCard index={report.index} />
      </Section>
    </div>
  );
}

const shade = (n: number, max: number) => {
  if (n <= 0 || max <= 0) return "";
  const r = n / max;
  return r > 0.75 ? "bg-accent/30" : r > 0.5 ? "bg-accent/20" : r > 0.25 ? "bg-accent/12" : "bg-accent/6";
};

export function Matrix({ report }: { report: CoverageReport }) {
  const types = report.types.map((t) => t.doc_type);
  for (const c of report.connectors) for (const k of Object.keys(c.by_type)) if (!types.includes(k)) types.push(k);
  const max = Math.max(0, ...report.connectors.flatMap((c) => Object.values(c.by_type)));
  const maxDocs = Math.max(0, ...report.connectors.map((c) => c.documents));
  return (
    <div className="card overflow-x-auto">
      <table className="w-full text-sm">
        <caption className="sr-only">Documents per connector and type</caption>
        <thead className="text-left text-xs text-muted">
          <tr>
            <th scope="col" className="px-3 py-2 font-medium">Connector</th>
            {types.map((t) => (
              <th key={t} scope="col" className="px-2 py-2 text-right font-medium">{docTypeLabel(t)}</th>
            ))}
            <th scope="col" className="px-3 py-2 text-right font-medium">Total</th>
          </tr>
        </thead>
        <tbody>
          {report.connectors.map((c) => (
            <tr key={c.id} className="border-t border-border">
              <th scope="row" className="px-3 py-2 text-left font-medium">
                {c.name} <span className="chip ml-1 font-normal">{c.kind}</span>
              </th>
              {types.map((t) => {
                const n = c.by_type[t] ?? 0;
                return (
                  <td key={t} className={`px-2 py-2 text-right tabular-nums ${shade(n, max)} ${n ? "" : "text-muted/60"}`}>
                    {n || "·"}
                  </td>
                );
              })}
              <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                <span className="mr-2">{c.documents}</span>
                <Bar value={c.documents} max={maxDocs} className="w-16" />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function ExtractionTable({ types }: { types: CoverageType[] }) {
  if (types.length === 0) return <Empty>No documents have a type yet. Types are assigned while documents are read.</Empty>;
  return (
    <>
      <div className="card overflow-x-auto">
        <table className="w-full text-sm">
          <caption className="sr-only">Fact extraction status per document type</caption>
          <thead className="text-left text-xs text-muted">
            <tr>
              <th scope="col" className="px-3 py-2 font-medium">Type</th>
              <th scope="col" className="px-3 py-2 font-medium">Progress</th>
              {EXTRACTION_COLS.map((c) => (
                <th key={c.key} scope="col" className="px-2 py-2 text-right font-medium" title={c.help}>{c.label}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {types.map((t) => (
              <tr key={t.doc_type} className="border-t border-border">
                <th scope="row" className="px-3 py-2 text-left font-medium">
                  {docTypeLabel(t.doc_type)} <span className="text-xs font-normal text-muted">({t.documents})</span>
                </th>
                <td className="px-3 py-2">
                  <StackBar t={t} />
                </td>
                {EXTRACTION_COLS.map((c) => {
                  const n = t[c.key] ?? 0;
                  const tone = n === 0 ? "text-muted/60" : c.key === "failed" ? "font-medium text-bad" : c.key === "stale" || c.key === "missing" ? "text-warn" : "";
                  return (
                    <td key={c.key} className={`px-2 py-2 text-right tabular-nums ${tone}`}>
                      {n || "·"}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted" aria-label="Legend">
        {EXTRACTION_COLS.map((c) => (
          <li key={c.key} className="inline-flex items-center gap-1.5" title={c.help}>
            <span aria-hidden className={`inline-block h-2 w-2 rounded-sm ${c.bar}`} />
            {c.label}: {c.help.toLowerCase()}
          </li>
        ))}
      </ul>
    </>
  );
}

function StackBar({ t }: { t: CoverageType }) {
  const total = t.documents || EXTRACTION_COLS.reduce((n, c) => n + (t[c.key] ?? 0), 0);
  return (
    <span aria-hidden className="flex h-2 w-40 overflow-hidden rounded-full bg-surface ring-1 ring-border">
      {total > 0 &&
        EXTRACTION_COLS.map((c) => {
          const n = t[c.key] ?? 0;
          return n > 0 ? <span key={c.key} className={`h-full ${c.bar}`} style={{ width: `${(n / total) * 100}%` }} /> : null;
        })}
    </span>
  );
}

export function IndexCard({ index }: { index: CoverageReport["index"] }) {
  return (
    <dl className="card grid max-w-2xl gap-x-6 gap-y-2 p-4 text-sm sm:grid-cols-[10rem_1fr]">
      {index.error && (
        <>
          <dt className="text-bad">Error</dt>
          <dd role="alert" className="text-xs text-bad">{index.error}</dd>
        </>
      )}
      <dt className="text-muted">Backend</dt>
      <dd className="font-mono text-xs leading-5">{index.backend}</dd>
      <dt className="text-muted">Keyword search</dt>
      <dd className="font-mono text-xs leading-5">{index.lexical}</dd>
      <dt className="text-muted">Writers</dt>
      <dd className="flex flex-wrap gap-1">
        {index.writers.map((w) => (
          <span key={w} className="chip">{w}</span>
        ))}
      </dd>
      <dt className="text-muted">Waiting to index</dt>
      <dd>{index.reindex_pending > 0 ? <Badge tone="warn">{index.reindex_pending} documents</Badge> : <span className="text-ok">none</span>}</dd>
      <dt className="text-muted">Behind the source</dt>
      <dd>
        {index.stale > 0 ? (
          <Badge tone="warn" title="Indexed version or permissions older than the document">{index.stale} documents</Badge>
        ) : (
          <span className="text-ok">none</span>
        )}
      </dd>
      <dt className="text-muted">Last indexed</dt>
      <dd title={fmtTime(index.last_indexed_at)}>{index.last_indexed_at ? relativeTime(index.last_indexed_at) : "never"}</dd>
    </dl>
  );
}
