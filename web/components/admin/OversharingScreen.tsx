"use client";

import { keepPreviousData, useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useState } from "react";
import { ErrorNote, PageTitle } from "@/components/ui";
import { accessHref, docTypeLabel, pct, reasonHelp, reasonLabel, REASON_LABEL } from "@/lib/admin";
import type { OversharedItem, OversharedReport } from "@/lib/admin-types";
import { api } from "@/lib/api";
import { Badge, Bar, Empty, Loading, Note, OffsetPager, SourceLink, Tile } from "./bits";

const PAGE = 50;

export function OversharingScreen() {
  const params = useSearchParams();
  const [connector, setConnector] = useState(params.get("connector") ?? "");
  const [sensitive, setSensitive] = useState(false);
  const [offset, setOffset] = useState(0);
  const connectors = useQuery({ queryKey: ["admin", "access-connectors"], queryFn: api.accessConnectors });
  const q = useQuery({
    queryKey: ["admin", "overshared", connector, sensitive, offset],
    queryFn: () => api.overshared({ connector_id: connector || undefined, sensitive_only: sensitive, offset, limit: PAGE }),
    placeholderData: keepPreviousData,
  });
  return (
    <>
      <PageTitle sub="Documents that most of the company can open, ranked by how many people can see them and how sensitive they look.">Oversharing</PageTitle>
      <div className="space-y-5">
        <Note>
          <span className="text-muted">
            An assistant shows people anything they can technically open. A salary sheet shared with “everyone” years ago becomes an answer to
            anyone who asks. This report changes nothing: fix the sharing in the source system, and the next sync picks it up.
          </span>
        </Note>
        {q.data && <Summary r={q.data} />}
        <form className="flex flex-wrap items-end gap-4" aria-label="Filters" onSubmit={(e) => e.preventDefault()}>
          <div className="min-w-56">
            <label htmlFor="os-conn" className="label">Connector</label>
            <select
              id="os-conn"
              className="input"
              value={connector}
              onChange={(e) => {
                setConnector(e.target.value);
                setOffset(0);
              }}
            >
              <option value="">All connectors</option>
              {connectors.data?.connectors.map((c) => (
                <option key={c.id} value={c.id}>{c.name}</option>
              ))}
              {connector && connectors.data && !connectors.data.connectors.some((c) => c.id === connector) && <option value={connector}>{connector}</option>}
            </select>
          </div>
          <label className="flex items-center gap-2 pb-1.5 text-sm">
            <input
              type="checkbox"
              checked={sensitive}
              onChange={(e) => {
                setSensitive(e.target.checked);
                setOffset(0);
              }}
            />
            Sensitive documents only
          </label>
          {q.isFetching && !q.isPending && <span role="status" className="pb-1.5 text-xs text-muted">Updating…</span>}
        </form>
        <ErrorNote error={q.error} />
        {q.isPending && <Loading />}
        {q.data && (
          <>
            <OverTable r={q.data} offset={offset} filtered={!!connector || sensitive} />
            <OffsetPager offset={offset} limit={PAGE} next={q.data.next_offset} total={q.data.total} onChange={setOffset} label="Report pages" />
          </>
        )}
      </div>
    </>
  );
}

export function Summary({ r }: { r: OversharedReport }) {
  const s = r.summary;
  const reasons = Object.entries(s.by_reason ?? {}).filter(([, n]) => n > 0);
  return (
    <div className="space-y-3">
      <div role="group" aria-label="Summary" className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <Tile label="Documents checked" value={s.documents} />
        <Tile label="Flagged" value={s.flagged} tone={s.flagged ? "warn" : "ok"} sub={s.documents ? `${pct(s.flagged / s.documents)} of documents` : undefined} />
        <Tile label="Sensitive and flagged" value={s.sensitive_flagged} tone={s.sensitive_flagged ? "bad" : "ok"} sub="fix these first" />
        <Tile label="People in workspace" value={r.population} sub={`flag above ${pct(r.threshold.ratio)} reach`} />
      </div>
      {reasons.length > 0 && (
        <ul className="flex flex-wrap gap-2" aria-label="Flagged documents by reason">
          {reasons.map(([k, n]) => (
            <li key={k} className="chip gap-1.5 px-2 py-0.5" title={reasonHelp(k, r.threshold)}>
              <span className="font-sans text-xs text-fg">{reasonLabel(k)}</span>
              <span className="tabular-nums">{n}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function OverTable({ r, offset, filtered }: { r: OversharedReport; offset: number; filtered: boolean }) {
  if (r.items.length === 0)
    return (
      <Empty>
        {filtered
          ? "No flagged documents match these filters."
          : "Nothing is overshared: no document reaches more than the threshold or uses a public, domain-wide or everyone grant."}
      </Empty>
    );
  return (
    <div className="card overflow-x-auto">
      <table className="w-full text-sm">
        <caption className="sr-only">Overshared documents, most exposed first</caption>
        <thead className="text-left text-xs text-muted">
          <tr>
            <th scope="col" className="px-3 py-2 text-right font-medium">#</th>
            <th scope="col" className="px-3 py-2 font-medium">Document</th>
            <th scope="col" className="px-3 py-2 font-medium">Who can see it</th>
            <th scope="col" className="px-3 py-2 font-medium">Why flagged</th>
            <th scope="col" className="px-3 py-2 font-medium">Sensitive</th>
            <th scope="col" className="px-3 py-2 text-right font-medium">Review</th>
          </tr>
        </thead>
        <tbody>
          {r.items.map((it, i) => (
            <OverRow key={it.doc_id} it={it} rank={offset + i + 1} population={r.population} threshold={r.threshold} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function OverRow({ it, rank, population, threshold }: { it: OversharedItem; rank: number; population: number; threshold: OversharedReport["threshold"] }) {
  const tone = it.ratio >= threshold.ratio ? "bad" : "warn";
  return (
    <tr className="border-t border-border align-top">
      <td className="px-3 py-2 text-right text-xs tabular-nums text-muted">{rank}</td>
      <td className="max-w-64 px-3 py-2">
        <div className="font-medium">{it.title ?? it.doc_id}</div>
        <div className="mt-0.5 flex flex-wrap items-center gap-1 text-xs text-muted">
          <span>{it.connector_name ?? "unknown source"}</span>
          {it.connector_kind && <span className="chip">{it.connector_kind}</span>}
          {it.doc_type && <span className="chip">{docTypeLabel(it.doc_type)}</span>}
        </div>
        <div className="mt-1">
          <SourceLink uri={it.uri} />
        </div>
      </td>
      <td className="whitespace-nowrap px-3 py-2">
        <div className="tabular-nums">
          <span className="font-medium">{it.reach}</span> <span className="text-xs text-muted">of {population}</span>
        </div>
        <div className="flex items-center gap-1.5 text-xs">
          <Bar value={it.ratio} max={1} tone={tone} className="w-16" />
          <span className="tabular-nums text-muted">{pct(it.ratio)}</span>
        </div>
      </td>
      <td className="px-3 py-2">
        <ul className="flex max-w-52 flex-wrap gap-1">
          {it.reasons.map((x, i) => (
            <li key={`${x.kind}-${i}`}>
              <span className="chip border-warn/40 text-warn" title={`${reasonHelp(x.kind, threshold)}${x.key ? ` (${x.key})` : ""}${x.reach !== null && x.reach !== undefined ? `: ${x.reach} people` : ""}`}>
                {REASON_LABEL[x.kind as keyof typeof REASON_LABEL] ?? reasonLabel(x.kind)}
              </span>
              <span className="sr-only">: {reasonHelp(x.kind, threshold)}</span>
            </li>
          ))}
        </ul>
        {it.reasons.find((x) => x.key && x.key !== x.kind) && (
          <div className="mt-1 max-w-52 truncate font-mono text-[11px] text-muted">
            {it.reasons
              .filter((x) => x.key && x.key !== x.kind)
              .map((x) => x.key)
              .join(", ")}
          </div>
        )}
      </td>
      <td className="px-3 py-2">
        {it.sensitivity.length === 0 ? (
          <span className="text-xs text-muted">{it.sensitive ? "yes" : "no signal"}</span>
        ) : (
          <ul className="flex max-w-40 flex-wrap gap-1">
            {it.sensitivity.map((s) => (
              <li key={`${s.kind}-${s.value}`}>
                <Badge tone="bad" title={s.kind === "title" ? `The title mentions “${s.value}”` : `Document type: ${docTypeLabel(s.value)}`}>
                  {s.kind === "doc_type" ? docTypeLabel(s.value) : `“${s.value}”`}
                </Badge>
              </li>
            ))}
          </ul>
        )}
      </td>
      <td className="px-3 py-2 text-right">
        <Link href={accessHref(null, it.doc_id)} className="btn whitespace-nowrap" aria-label={`See who can see ${it.title ?? it.doc_id}`}>
          Review
        </Link>
      </td>
    </tr>
  );
}
