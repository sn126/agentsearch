"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { ErrorNote, PageTitle, Section, StatusDot } from "@/components/ui";
import { fmtTime } from "@/lib/admin";
import type { AccessConnectorsReport, ConnectorPermission, DirectorySource, UnresolvedPrincipal } from "@/lib/admin-types";
import { api } from "@/lib/api";
import { relativeTime, skipReasonText } from "@/lib/connectors";
import { Badge, Bar, DataTable, Empty, Loading, Note, Th, Tile, Tiles } from "./bits";

export function PermissionsScreen() {
  const q = useQuery({ queryKey: ["admin", "access-connectors"], queryFn: api.accessConnectors });
  return (
    <>
      <PageTitle sub="Does every synced document carry its source permissions, and does every person and group named in them map to someone we know?">
        Connectors &amp; permissions
      </PageTitle>
      <ErrorNote error={q.error} />
      {q.isPending && <Loading />}
      {q.data && <PermissionsView report={q.data} />}
    </>
  );
}

const SOURCE_LABEL: Record<string, string> = { entra: "Microsoft Entra ID", google: "Google Workspace" };

export function PermissionsView({ report }: { report: AccessConnectorsReport }) {
  const id = report.identity ?? { users: 0, groups: 0, external: 0, memberships: 0 };
  return (
    <div className="space-y-8">
      <Tiles label="Identity">
        <Tile label="People" value={id.users} />
        <Tile label="Groups" value={id.groups} />
        <Tile label="External people" value={id.external} sub="guests from other domains" />
        <Tile label="Memberships" value={id.memberships} />
        <Tile label="Unresolved entries" value={report.unresolved_total} tone={report.unresolved_total > 0 ? "warn" : "ok"} sub="names in permissions we cannot map" />
      </Tiles>

      <Section title="Per connector" sub="Every sync refreshes permissions. Documents without permissions are visible to nobody; broad documents are visible to most people.">
        {report.connectors.length === 0 ? (
          <Empty>
            No connectors yet. <Link href="/connectors" className="text-accent underline">Connect a source</Link> and its permissions show up here after the first sync.
          </Empty>
        ) : (
          <ConnectorTable rows={report.connectors} />
        )}
      </Section>

      <Section title="Unresolved permission entries" sub="People and groups that documents are shared with, but that no directory sync or sign-in has created yet.">
        <Unresolved items={report.unresolved} total={report.unresolved_total} />
      </Section>

      <Section title="Directory sync" sub="Group memberships come from your identity provider, so group permissions work before people sign in.">
        <Directory sources={report.directory ?? []} />
      </Section>
    </div>
  );
}

function ConnectorTable({ rows }: { rows: ConnectorPermission[] }) {
  return (
    <DataTable
      caption="Permission status per connector"
      head={
        <>
          <Th>Connector</Th>
          <Th right>Documents</Th>
          <Th right>No permissions</Th>
          <Th right>Broad</Th>
          <Th>Names resolved</Th>
          <Th>Permissions synced</Th>
          <Th>Last sync</Th>
          <Th>Skipped</Th>
        </>
      }
    >
      {rows.map((c) => (
        <ConnectorPermRow key={c.id} c={c} />
      ))}
    </DataTable>
  );
}

export function ConnectorPermRow({ c }: { c: ConnectorPermission }) {
  const ref = c.principals_referenced || c.principals_resolved + c.principals_unresolved;
  const reasons = Object.entries(c.skip_reasons ?? {}).filter(([, n]) => n > 0);
  return (
    <tr className="border-t border-border align-top">
      <td className="px-3 py-2">
        <Link href="/connectors" className="whitespace-nowrap font-medium text-accent hover:underline">
          {c.name}
        </Link>
        <div className="mt-0.5 flex flex-wrap items-center gap-1 text-xs text-muted">
          <span className="chip">{c.kind}</span>
          {c.paused && <Badge tone="warn">paused</Badge>}
        </div>
      </td>
      <td className="px-3 py-2 text-right tabular-nums">{c.documents}</td>
      <td className="px-3 py-2 text-right tabular-nums">
        {c.documents_without_acl > 0 ? <Badge tone="bad" title="Nobody can see these until the source returns their permissions">{c.documents_without_acl}</Badge> : <span className="text-muted">0</span>}
      </td>
      <td className="px-3 py-2 text-right tabular-nums">
        {c.broad_documents > 0 ? (
          <Link href={`/admin/oversharing?connector=${encodeURIComponent(c.id)}`} title="Shared publicly, with a whole domain, an everyone group or a link">
            <Badge tone="warn">{c.broad_documents}</Badge>
          </Link>
        ) : (
          <span className="text-muted">0</span>
        )}
      </td>
      <td className="px-3 py-2">
        <div className="flex items-center gap-2 text-xs">
          <Bar value={c.principals_resolved} max={ref} tone={c.principals_unresolved ? "warn" : "ok"} className="w-16" />
          <span className="whitespace-nowrap tabular-nums">
            {c.principals_resolved} of {ref}
          </span>
        </div>
        {c.principals_unresolved > 0 && <div className="mt-0.5 text-xs text-warn">{c.principals_unresolved} unresolved</div>}
      </td>
      <td className="whitespace-nowrap px-3 py-2 text-xs text-muted" title={fmtTime(c.last_acl_sync_at)}>
        {c.last_acl_sync_at ? relativeTime(c.last_acl_sync_at) : "never"}
      </td>
      <td className="max-w-56 px-3 py-2">
        {c.last_sync_status ? <StatusDot state={c.last_sync_status} /> : <span className="text-xs text-muted">no sync yet</span>}
        {c.last_sync_error && <p className="mt-0.5 line-clamp-2 text-xs text-bad" title={c.last_sync_error}>{c.last_sync_error}</p>}
      </td>
      <td className="px-3 py-2">
        {c.skipped_total === 0 ? (
          <span className="text-xs text-muted">none</span>
        ) : (
          <div className="space-y-1">
            <span className="text-xs tabular-nums">{c.skipped_total} files</span>
            <div className="flex max-w-64 flex-wrap gap-1">
              {reasons.map(([k, n]) => (
                <span key={k} className="chip whitespace-nowrap" title={skipReasonText(k)}>
                  {k.replace(/_/g, " ")} · {n}
                </span>
              ))}
            </div>
          </div>
        )}
      </td>
    </tr>
  );
}

export function Unresolved({ items, total }: { items: UnresolvedPrincipal[]; total: number }) {
  if (items.length === 0)
    return (
      <Note tone="ok">
        <span className="text-ok">Every person and group in document permissions is known.</span>
      </Note>
    );
  return (
    <div className="space-y-3">
      <Note>
        <span className="text-muted">
          An unresolved entry grants nothing yet: no one gets access through it until a directory sync or a sign-in creates that person or group.
          Deny entries that are unresolved also block nobody, so check those first.
        </span>
      </Note>
      <DataTable
        caption="Unresolved permission entries"
        head={
          <>
            <Th>Entry</Th>
            <Th>Effect</Th>
            <Th right>Documents</Th>
            <Th>Connectors</Th>
          </>
        }
      >
        {items.map((u) => (
          <tr key={`${u.key}/${u.effect}`} className="border-t border-border">
            <td className="px-3 py-2 font-mono text-xs">{u.key}</td>
            <td className="px-3 py-2">{u.effect === "deny" ? <Badge tone="bad">deny</Badge> : <Badge tone="ok">allow</Badge>}</td>
            <td className="px-3 py-2 text-right tabular-nums">{u.documents}</td>
            <td className="px-3 py-2 text-xs">{u.connectors.map((c) => c.name).join(", ") || <span className="text-muted">none</span>}</td>
          </tr>
        ))}
      </DataTable>
      {total > items.length && <p className="text-xs text-muted">Showing the {items.length} entries on the most documents, of {total}.</p>}
    </div>
  );
}

function statNumbers(stats: Record<string, unknown> | null | undefined): [string, number][] {
  return Object.entries(stats ?? {}).filter((e): e is [string, number] => typeof e[1] === "number");
}

export function Directory({ sources }: { sources: DirectorySource[] }) {
  if (sources.length === 0)
    return (
      <Empty>
        No directory sync is set up. Until one is, groups only gain members when people sign in with single sign-on, so a document shared
        with a group stays invisible to members who have never signed in. Connect Microsoft Entra ID or Google Workspace through the directory
        API to fix that.
      </Empty>
    );
  return (
    <ul className="grid gap-3 md:grid-cols-2">
      {sources.map((s) => {
        const run = s.runs?.[0] ?? null;
        const errors = (run?.errors ?? []).map((e) => (typeof e === "string" ? e : JSON.stringify(e)));
        return (
          <li key={s.source} className="card space-y-2 p-4 text-sm">
            <div className="flex items-center justify-between gap-2">
              <p className="font-medium">{SOURCE_LABEL[s.source] ?? s.source}</p>
              {s.paused ? <Badge tone="warn">paused</Badge> : run?.status ? <StatusDot state={run.status} /> : <Badge>never run</Badge>}
            </div>
            <dl className="grid grid-cols-[7rem_1fr] gap-y-1 text-xs">
              <dt className="text-muted">Schedule</dt>
              <dd className="font-mono">{s.schedule_cron ?? "manual"}</dd>
              <dt className="text-muted">Last run</dt>
              <dd title={fmtTime(run?.finished_at ?? run?.started_at)}>
                {run ? relativeTime(run.finished_at ?? run.started_at) : "never"}
                {run?.dry_run && <span className="chip ml-1">dry run</span>}
              </dd>
              {s.next_fire_at && !s.paused && (
                <>
                  <dt className="text-muted">Next run</dt>
                  <dd title={fmtTime(s.next_fire_at)}>{relativeTime(s.next_fire_at)}</dd>
                </>
              )}
              {statNumbers(run?.stats).length > 0 && (
                <>
                  <dt className="text-muted">Synced</dt>
                  <dd className="flex flex-wrap gap-1">
                    {statNumbers(run?.stats).map(([k, n]) => (
                      <span key={k} className="chip">
                        {k.replace(/_/g, " ")} {n}
                      </span>
                    ))}
                  </dd>
                </>
              )}
            </dl>
            {errors.length > 0 && (
              <ul className="space-y-0.5 text-xs text-bad">
                {errors.slice(0, 3).map((e, i) => (
                  <li key={i}>{e}</li>
                ))}
                {errors.length > 3 && <li className="text-muted">and {errors.length - 3} more</li>}
              </ul>
            )}
          </li>
        );
      })}
    </ul>
  );
}
