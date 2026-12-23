"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useEffect, useState } from "react";
import { useMe } from "@/components/ScopeGate";
import { CopyButton } from "@/components/SecretOnce";
import { ErrorNote, PageTitle, Section, StatusDot } from "@/components/ui";
import { can, daysText, ERASURE_REASON, erasureSubject, fmtTime, RETENTION_KINDS, roleOf, slaStatus } from "@/lib/admin";
import type { AccessDocument, ErasureRequest, ErasureVerify, RetentionPolicy, RetentionReport, Tombstone } from "@/lib/admin-types";
import { api } from "@/lib/api";
import { relativeTime } from "@/lib/connectors";
import { Badge, ConfirmInline, DataTable, Empty, Loading, Note, Th } from "./bits";
import { DocumentPicker } from "./Picker";

const KEY = ["admin", "erasure"] as const;

export function ErasureScreen() {
  const me = useMe();
  const role = roleOf(me.data);
  const manage = can(role, "erasure.manage");
  const retention = useQuery({ queryKey: [...KEY, "retention"], queryFn: api.retention });
  const sla = retention.data?.erasure_sla_hours;
  return (
    <>
      <PageTitle sub="Requests to erase a document or a person from every store, the receipts that prove it, and how long data is kept.">
        Erasure &amp; retention
      </PageTitle>
      <div className="space-y-10">
        <Section title="Erasure requests" sub={`Each request must finish within ${sla ?? 24} hours. A completed request leaves a receipt listing what was purged from each store.`}>
          <Requests />
        </Section>
        {manage && (
          <Section title="File an erasure" sub="Erase one document or everything about one person. The source system is not touched.">
            <FileErasure documentsPicker={can(role, "access.review")} />
          </Section>
        )}
        <Section title="Tombstones" sub="A tombstone stops the next sync from importing an erased document again.">
          <Tombstones manage={manage} />
        </Section>
        <Section title="Retention" sub="How long each kind of data is kept before it is deleted automatically.">
          <ErrorNote error={retention.error} />
          {retention.isPending && <Loading />}
          {retention.data && <Retention report={retention.data} manage={manage} />}
        </Section>
      </div>
    </>
  );
}

// ---------- requests ----------

/** The current time, refreshed every minute (deadline countdowns). */
function useNow(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 60_000);
    return () => clearInterval(t);
  }, []);
  return now;
}

const STATES = ["", "scheduled", "running", "completed", "failed", "cancelled"] as const;

function Requests() {
  const [state, setState] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const now = useNow();
  const q = useQuery({ queryKey: [...KEY, "requests", state], queryFn: () => api.erasureRequests({ state: state || undefined }) });
  return (
    <div className="space-y-3">
      <div className="flex items-end gap-3">
        <div className="w-48">
          <label htmlFor="er-state" className="label">State</label>
          <select id="er-state" className="input" value={state} onChange={(e) => setState(e.target.value)}>
            {STATES.map((s) => (
              <option key={s} value={s}>{s || "All states"}</option>
            ))}
          </select>
        </div>
      </div>
      <ErrorNote error={q.error} />
      {q.isPending && <Loading />}
      {q.data && <RequestTable items={q.data} open={open} onOpen={setOpen} filtered={!!state} now={now} />}
    </div>
  );
}

export function RequestTable({
  items,
  open,
  onOpen,
  filtered,
  now,
}: {
  items: ErasureRequest[];
  open: string | null;
  onOpen: (id: string | null) => void;
  filtered?: boolean;
  now: number;
}) {
  if (items.length === 0)
    return <Empty>{filtered ? "No requests in this state." : "No erasure requests yet. Requests appear here when a source deletes a document, retention expires it, or an admin files one."}</Empty>;
  return (
    <DataTable
      caption="Erasure requests"
      head={
        <>
          <Th>Subject</Th>
          <Th>Reason</Th>
          <Th>State</Th>
          <Th>Requested</Th>
          <Th>Deadline</Th>
          <Th right>Receipt</Th>
        </>
      }
    >
      {items.map((r) => {
        const sla = slaStatus(r, now);
        const isOpen = open === r.id;
        return (
          <Fragment key={r.id}>
            <tr className={`border-t border-border align-top ${sla.overdue ? "bg-bad/5" : ""}`}>
              <td className="max-w-72 px-3 py-2">
                <div className="flex items-center gap-1.5">
                  <span className="chip">{r.kind}</span>
                  <span className="truncate font-medium">{erasureSubject(r)}</span>
                </div>
                {r.error && <p className="mt-0.5 text-xs text-bad">{r.error}</p>}
              </td>
              <td className="px-3 py-2 text-xs">{ERASURE_REASON[r.reason] ?? r.reason}</td>
              <td className="px-3 py-2">
                <StatusDot state={r.state} />
              </td>
              <td className="whitespace-nowrap px-3 py-2 text-xs text-muted" title={fmtTime(r.requested_at)}>
                {relativeTime(r.requested_at, now)}
                {r.requested_by && <div>by {r.requested_by}</div>}
              </td>
              <td className="whitespace-nowrap px-3 py-2 text-xs">
                {sla.overdue ? <Badge tone="bad">{sla.text}</Badge> : <span className={sla.tone === "ok" ? "text-ok" : sla.tone === "warn" ? "text-warn" : "text-muted"}>{sla.text}</span>}
                {r.completed_at && <div className="text-muted" title={fmtTime(r.completed_at)}>finished {relativeTime(r.completed_at, now)}</div>}
              </td>
              <td className="px-3 py-2 text-right">
                <button type="button" className="btn whitespace-nowrap" onClick={() => onOpen(isOpen ? null : r.id)} aria-expanded={isOpen} aria-controls={`er-${r.id}`}>
                  {isOpen ? "Hide" : r.receipt ? "Receipt" : "Details"}
                </button>
              </td>
            </tr>
            {isOpen && (
              <tr className="border-t border-dashed border-border">
                <td colSpan={6} id={`er-${r.id}`} className="bg-surface/60 px-4 py-4">
                  <RequestDetail r={r} />
                </td>
              </tr>
            )}
          </Fragment>
        );
      })}
    </DataTable>
  );
}

export function RequestDetail({ r }: { r: ErasureRequest }) {
  const rc = r.receipt;
  return (
    <div className="space-y-4 text-sm" aria-label="Erasure request details" role="region">
      <dl className="grid gap-x-6 gap-y-1 sm:grid-cols-[9rem_1fr]">
        <dt className="text-muted">Request</dt>
        <dd className="font-mono text-xs leading-5">{r.id}</dd>
        <dt className="text-muted">Subject key</dt>
        <dd className="break-all font-mono text-xs leading-5">{r.subject_key}</dd>
        <dt className="text-muted">Requested</dt>
        <dd>{fmtTime(r.requested_at)}{r.requested_by && <span className="text-muted"> by {r.requested_by}</span>}</dd>
        <dt className="text-muted">Deadline</dt>
        <dd>{fmtTime(r.due_at)}</dd>
        {r.started_at && (
          <>
            <dt className="text-muted">Started</dt>
            <dd>{fmtTime(r.started_at)}</dd>
          </>
        )}
        {r.completed_at && (
          <>
            <dt className="text-muted">Completed</dt>
            <dd>
              {fmtTime(r.completed_at)}{" "}
              {rc?.within_sla === true && <Badge tone="ok">within deadline</Badge>}
              {rc?.within_sla === false && <Badge tone="warn">after deadline</Badge>}
            </dd>
          </>
        )}
      </dl>
      {!rc ? (
        <p className="text-muted">No receipt yet: the receipt is written when the erasure completes.</p>
      ) : (
        <>
          <DataTable caption="What was purged from each store" visibleCaption head={<><Th>Store</Th><Th right>Purged</Th><Th right>Remaining</Th><Th>When</Th></>}>
            {rc.stores.map((s) => (
              <tr key={`${s.store}-${s.kind ?? ""}`} className="border-t border-border">
                <td className="px-3 py-1.5">
                  {s.store}
                  {s.kind && <span className="ml-1 text-xs text-muted">{s.kind}</span>}
                </td>
                <td className="px-3 py-1.5 text-right tabular-nums">{s.purged}</td>
                <td className="px-3 py-1.5 text-right tabular-nums">{s.remaining === null ? <span className="text-muted">not checked</span> : s.remaining > 0 ? <Badge tone="bad">{s.remaining}</Badge> : <span className="text-ok">0</span>}</td>
                <td className="px-3 py-1.5 text-xs text-muted">{fmtTime(s.at)}</td>
              </tr>
            ))}
            <tr className="border-t border-border font-medium">
              <td className="px-3 py-1.5">Total</td>
              <td className="px-3 py-1.5 text-right tabular-nums">{rc.purged_total}</td>
              <td colSpan={2} />
            </tr>
          </DataTable>
          {rc.not_covered.length > 0 && (
            <Note tone="warn">
              <p className="text-warn">Not covered by this erasure:</p>
              <ul className="mt-0.5 list-disc pl-5 text-xs">
                {rc.not_covered.map((x) => (
                  <li key={x}>{x}</li>
                ))}
              </ul>
            </Note>
          )}
          {r.receipt_digest && (
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="text-muted">Receipt digest</span>
              <code className="break-all rounded border border-border bg-raised px-1.5 py-0.5 font-mono">{r.receipt_digest}</code>
              <CopyButton value={r.receipt_digest} label="Copy" ariaLabel="Copy the receipt digest" />
            </div>
          )}
          <VerifyReceipt id={r.id} />
        </>
      )}
    </div>
  );
}

function VerifyReceipt({ id }: { id: string }) {
  const [subject, setSubject] = useState("");
  const v = useMutation({ mutationFn: () => api.verifyErasure(id, subject.trim() || undefined) });
  return (
    <div className="space-y-2">
      <form
        className="flex flex-wrap items-end gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          v.mutate();
        }}
      >
        <div className="w-72">
          <label htmlFor={`vr-${id}`} className="label">
            Subject id <span className="font-normal">(optional: check the receipt is about this document or person)</span>
          </label>
          <input id={`vr-${id}`} className="input font-mono text-xs" placeholder="document id or user id" value={subject} onChange={(e) => setSubject(e.target.value)} />
        </div>
        <button type="submit" className="btn" disabled={v.isPending}>
          {v.isPending ? "Verifying…" : "Verify receipt"}
        </button>
      </form>
      <div aria-live="polite">
        <ErrorNote error={v.error} />
        {v.data && <VerifyOutcome v={v.data} />}
      </div>
    </div>
  );
}

export function VerifyOutcome({ v }: { v: ErasureVerify }) {
  const left = Object.entries(v.remaining ?? {}).filter(([, n]) => n > 0);
  const good = v.digest_ok && v.subject_matches !== false && left.length === 0;
  return (
    <div role="status" data-testid="verify-receipt" className={`rounded-md border px-3 py-2 text-sm ${good ? "border-ok/40 bg-ok/5" : "border-bad/40 bg-bad/5"}`}>
      <ul className="space-y-0.5">
        <li className={v.digest_ok ? "text-ok" : "text-bad"}>{v.digest_ok ? "The receipt is unchanged since it was written." : "The receipt does not match its digest: it was changed."}</li>
        <li className={v.subject_matches === false ? "text-bad" : v.subject_matches ? "text-ok" : "text-muted"}>
          {v.subject_matches === null ? "Subject not checked (no id given)." : v.subject_matches ? "The receipt is about this subject." : "The receipt is about a different subject."}
        </li>
        <li className={left.length ? "text-bad" : v.remaining ? "text-ok" : "text-muted"}>
          {v.remaining === null
            ? "Stores not re-checked."
            : left.length
              ? `Data is still present: ${left.map(([k, n]) => `${k} ${n}`).join(", ")}.`
              : "Re-checked every store: nothing remains."}
        </li>
      </ul>
    </div>
  );
}

// ---------- file an erasure ----------

function FileErasure({ documentsPicker }: { documentsPicker: boolean }) {
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <EraseDocument picker={documentsPicker} />
      <EraseUser />
    </div>
  );
}

function StrongConfirm({ what, busy, onYes, onCancel, error }: { what: string; busy: boolean; onYes: () => void; onCancel: () => void; error: unknown }) {
  const [sure, setSure] = useState(false);
  return (
    <div role="group" aria-label="Confirm erasure" className="space-y-2 rounded-md border border-bad/40 bg-bad/5 p-3 text-sm">
      <p className="font-medium text-bad">Erase {what}? This cannot be undone.</p>
      <p className="text-xs">
        Every copy, chunk, fact and index entry is purged from all stores within the deadline, and a tombstone stops the next sync re-importing it. Past
        answers that cited it lose their sources.
      </p>
      <label className="flex items-center gap-2 text-xs">
        <input type="checkbox" checked={sure} onChange={(e) => setSure(e.target.checked)} />I understand this is permanent.
      </label>
      <div className="flex gap-2">
        <button type="button" className="btn btn-danger" disabled={!sure || busy} onClick={onYes}>
          {busy ? "Filing…" : "Erase permanently"}
        </button>
        <button type="button" className="btn" onClick={onCancel}>
          Cancel
        </button>
      </div>
      <ErrorNote error={error} />
    </div>
  );
}

function EraseDocument({ picker }: { picker: boolean }) {
  const qc = useQueryClient();
  const [doc, setDoc] = useState<AccessDocument | null>(null);
  const [docId, setDocId] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [done, setDone] = useState<ErasureRequest | null>(null);
  const id = picker ? doc?.doc_id : docId.trim();
  const file = useMutation({
    mutationFn: () => api.eraseDocument(id!),
    onSuccess: (r) => {
      setDone(r);
      setConfirming(false);
      setDoc(null);
      setDocId("");
      qc.invalidateQueries({ queryKey: [...KEY] });
    },
  });
  return (
    <div className="card space-y-3 p-4">
      <h3 className="text-sm font-semibold">A document</h3>
      {picker ? (
        <DocumentPicker id="er-doc" value={doc} onChange={setDoc} />
      ) : (
        <div>
          <label htmlFor="er-docid" className="label">Document id</label>
          <input id="er-docid" className="input font-mono text-xs" value={docId} onChange={(e) => setDocId(e.target.value)} />
        </div>
      )}
      {confirming && id ? (
        <StrongConfirm what={`“${doc?.title ?? id}”`} busy={file.isPending} onYes={() => file.mutate()} onCancel={() => setConfirming(false)} error={file.error} />
      ) : (
        <button type="button" className="btn btn-danger" disabled={!id} onClick={() => setConfirming(true)}>
          Erase document…
        </button>
      )}
      {done && (
        <p role="status" className="text-xs text-ok">
          Request filed ({done.state}). Deadline {fmtTime(done.due_at)}.
        </p>
      )}
    </div>
  );
}

function EraseUser() {
  const qc = useQueryClient();
  const members = useQuery({ queryKey: ["members"], queryFn: api.listMembers });
  const [userId, setUserId] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [done, setDone] = useState<ErasureRequest | null>(null);
  const who = members.data?.find((m) => m.id === userId);
  const file = useMutation({
    mutationFn: () => api.eraseUser(userId),
    onSuccess: (r) => {
      setDone(r);
      setConfirming(false);
      setUserId("");
      qc.invalidateQueries({ queryKey: [...KEY] });
      qc.invalidateQueries({ queryKey: ["members"] });
    },
  });
  return (
    <div className="card space-y-3 p-4">
      <h3 className="text-sm font-semibold">A person</h3>
      <div>
        <label htmlFor="er-user" className="label">Member</label>
        <select id="er-user" className="input" value={userId} onChange={(e) => { setUserId(e.target.value); setConfirming(false); }}>
          <option value="">Choose a member…</option>
          {members.data?.map((m) => (
            <option key={m.id} value={m.id}>{m.email}</option>
          ))}
        </select>
        <p className="mt-1 text-xs text-muted">Removes the account, keys, questions, answers and audit identity details. Audit entries stay, without the name.</p>
      </div>
      <ErrorNote error={members.error} />
      {confirming && who ? (
        <StrongConfirm what={`everything about ${who.email}`} busy={file.isPending} onYes={() => file.mutate()} onCancel={() => setConfirming(false)} error={file.error} />
      ) : (
        <button type="button" className="btn btn-danger" disabled={!userId} onClick={() => setConfirming(true)}>
          Erase person…
        </button>
      )}
      {done && (
        <p role="status" className="text-xs text-ok">
          Request filed ({done.state}). Deadline {fmtTime(done.due_at)}.
        </p>
      )}
    </div>
  );
}

// ---------- tombstones ----------

function Tombstones({ manage }: { manage: boolean }) {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: [...KEY, "tombstones"], queryFn: api.tombstones });
  const [conn, setConn] = useState("");
  const [source, setSource] = useState("");
  const [confirming, setConfirming] = useState(false);
  const lift = useMutation({
    mutationFn: () => api.liftTombstone(conn, source.trim()),
    onSuccess: () => {
      setConfirming(false);
      setSource("");
      qc.invalidateQueries({ queryKey: [...KEY, "tombstones"] });
    },
  });
  const connectors = [...new Map((q.data ?? []).map((t) => [t.connector_id, t.connector_name ?? t.connector_id])).entries()];
  return (
    <div className="space-y-3">
      <ErrorNote error={q.error} />
      {q.isPending && <Loading />}
      {q.data && <TombstoneTable items={q.data} />}
      {manage && q.data && q.data.length > 0 && (
        <form
          className="card grid gap-3 p-4 md:grid-cols-[14rem_1fr_auto]"
          aria-label="Lift a tombstone"
          onSubmit={(e) => {
            e.preventDefault();
            if (conn && source.trim()) setConfirming(true);
          }}
        >
          <p className="text-xs text-muted md:col-span-3">
            Tombstones store only a hash of the source id, so type the id (file path or file id) of the document you want imported again.
          </p>
          <div>
            <label htmlFor="tb-conn" className="label">Connector</label>
            <select id="tb-conn" className="input" value={conn} onChange={(e) => setConn(e.target.value)}>
              <option value="">Choose…</option>
              {connectors.map(([id, name]) => (
                <option key={id} value={id}>{name}</option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="tb-src" className="label">Source id</label>
            <input id="tb-src" className="input font-mono text-xs" value={source} onChange={(e) => setSource(e.target.value)} placeholder="finance/salaries-2026.xlsx" />
          </div>
          <div className="flex items-end">
            {confirming ? (
              <ConfirmInline
                text="Lift it? The next sync may import the document again."
                yes="Yes, lift"
                busy={lift.isPending}
                busyLabel="Lifting…"
                onYes={() => lift.mutate()}
                onCancel={() => setConfirming(false)}
                label="Confirm lifting the tombstone"
              />
            ) : (
              <button type="submit" className="btn" disabled={!conn || !source.trim()}>
                Lift tombstone
              </button>
            )}
          </div>
          {lift.error && (
            <div className="md:col-span-3">
              <ErrorNote error={lift.error} />
            </div>
          )}
        </form>
      )}
    </div>
  );
}

export function TombstoneTable({ items }: { items: Tombstone[] }) {
  if (items.length === 0) return <Empty>No tombstones. Erasing a document creates one so the source cannot bring it back.</Empty>;
  return (
    <DataTable caption="Tombstones" head={<><Th>Connector</Th><Th>Source (hashed)</Th><Th>Kind</Th><Th>Request</Th><Th>Created</Th></>}>
      {items.map((t) => (
        <tr key={`${t.connector_id}-${t.source_key}`} className="border-t border-border">
          <td className="px-3 py-2">{t.connector_name ?? t.connector_id}</td>
          <td className="max-w-56 truncate px-3 py-2 font-mono text-xs" title={t.source_key}>{t.source_key}</td>
          <td className="px-3 py-2 text-xs">{t.persistent ? <Badge>permanent</Badge> : <span className="text-muted">until erased</span>}</td>
          <td className="px-3 py-2">{t.request_state ? <StatusDot state={t.request_state} /> : <span className="text-xs text-muted">none</span>}</td>
          <td className="px-3 py-2 text-xs text-muted" title={fmtTime(t.created_at)}>{relativeTime(t.created_at)}</td>
        </tr>
      ))}
    </DataTable>
  );
}

// ---------- retention ----------

export function Retention({ report, manage }: { report: RetentionReport; manage: boolean }) {
  const me = useMe();
  // Connector names: the permission report (admin, security admin) or the connector list (admin); ids only otherwise.
  const review = can(roleOf(me.data), "access.review");
  const perm = useQuery({ queryKey: ["admin", "access-connectors"], queryFn: api.accessConnectors, enabled: review });
  const list = useQuery({ queryKey: ["connectors"], queryFn: api.listConnectors, enabled: manage && !review });
  const tombs = useQuery({ queryKey: [...KEY, "tombstones"], queryFn: api.tombstones });
  const connectors = (perm.data?.connectors ?? list.data?.connectors ?? []).map((c) => ({ id: c.id, name: c.name }));
  const nameOf = (id: string) =>
    connectors.find((c) => c.id === id)?.name ?? tombs.data?.find((t) => t.connector_id === id && t.connector_name)?.connector_name ?? `connector ${id.slice(0, 8)}…`;
  return (
    <div className="space-y-4">
      <RetentionTable report={report} manage={manage} nameOf={nameOf} connectors={connectors} />
      <LegalHold report={report} manage={manage} nameOf={nameOf} connectors={connectors} />
    </div>
  );
}

type Conn = { id: string; name: string };

function useRetentionWrite() {
  const qc = useQueryClient();
  const done = () => qc.invalidateQueries({ queryKey: [...KEY, "retention"] });
  const put = useMutation({ mutationFn: api.setRetention, onSuccess: done });
  const clear = useMutation({ mutationFn: (v: { kind: string; connector_id?: string | null }) => api.clearRetention(v.kind, v.connector_id), onSuccess: done });
  return { put, clear };
}

export function RetentionTable({ report, manage, nameOf, connectors }: { report: RetentionReport; manage: boolean; nameOf: (id: string) => string; connectors: Conn[] }) {
  const { put, clear } = useRetentionWrite();
  return (
    <>
      <ErrorNote error={put.error ?? clear.error} />
      <DataTable
        caption="Retention per kind of data"
        head={
          <>
            <Th>Data</Th>
            <Th>Default</Th>
            <Th>Workspace setting</Th>
            <Th>Per connector</Th>
          </>
        }
      >
        {RETENTION_KINDS.map((k) => {
          const ws = report.policies.find((p) => p.kind === k.kind && !p.connector_id);
          const overrides = report.policies.filter((p) => p.kind === k.kind && p.connector_id);
          return (
            <tr key={k.kind} className="border-t border-border align-top">
              <td className="max-w-64 px-3 py-2">
                <div className="font-medium">{k.label}</div>
                <div className="text-xs text-muted">{k.help}</div>
              </td>
              <td className="whitespace-nowrap px-3 py-2 text-xs text-muted">{daysText(report.defaults[k.kind])}</td>
              <td className="px-3 py-2">
                <PolicyCell
                  kind={k.kind}
                  policy={ws}
                  fallback={report.defaults[k.kind]}
                  manage={manage}
                  busy={put.isPending || clear.isPending}
                  onSet={(days) => put.mutate({ kind: k.kind, connector_id: null, days })}
                  onClear={() => clear.mutate({ kind: k.kind, connector_id: null })}
                />
              </td>
              <td className="px-3 py-2">
                <ul className="space-y-1">
                  {overrides.map((o) => (
                    <li key={o.connector_id} className="flex flex-wrap items-center gap-1.5 text-xs">
                      <span className="font-medium">{nameOf(o.connector_id!)}</span>
                      <span>{daysText(o.days)}</span>
                      {manage && (
                        <button
                          type="button"
                          className="text-accent underline"
                          onClick={() => clear.mutate({ kind: k.kind, connector_id: o.connector_id })}
                          aria-label={`Remove the ${k.label.toLowerCase()} override for ${nameOf(o.connector_id!)}`}
                        >
                          remove
                        </button>
                      )}
                    </li>
                  ))}
                  {overrides.length === 0 && <li className="text-xs text-muted">none</li>}
                </ul>
                {manage && connectors.length > 0 && (
                  <AddOverride kind={k.kind} label={k.label} connectors={connectors.filter((c) => !overrides.some((o) => o.connector_id === c.id))} busy={put.isPending} onAdd={(cid, days) => put.mutate({ kind: k.kind, connector_id: cid, days })} />
                )}
              </td>
            </tr>
          );
        })}
      </DataTable>
    </>
  );
}

function PolicyCell({
  kind,
  policy,
  fallback,
  manage,
  busy,
  onSet,
  onClear,
}: {
  kind: string;
  policy: RetentionPolicy | undefined;
  fallback: number | null | undefined;
  manage: boolean;
  busy: boolean;
  onSet: (days: number | null) => void;
  onClear: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const [days, setDays] = useState("");
  const value = policy ? daysText(policy.days) : `${daysText(fallback)} (default)`;
  if (!editing)
    return (
      <div className="flex flex-wrap items-center gap-2">
        <span className={policy ? "font-medium" : "text-muted"}>{value}</span>
        {manage && (
          <button type="button" className="text-xs text-accent underline" onClick={() => setEditing(true)} aria-label={`Change retention for ${kind.replace(/_/g, " ")}`}>
            change
          </button>
        )}
      </div>
    );
  const n = Number(days);
  const valid = days.trim() !== "" && Number.isFinite(n) && n >= 0;
  return (
    <form
      className="flex flex-wrap items-center gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        if (valid) {
          onSet(n);
          setEditing(false);
        }
      }}
    >
      <label className="sr-only" htmlFor={`rt-${kind}`}>Days to keep</label>
      <input id={`rt-${kind}`} type="number" min={0} step="any" className="input w-24 py-1 text-xs" placeholder="days" value={days} onChange={(e) => setDays(e.target.value)} />
      <button type="submit" className="btn px-2 py-1 text-xs" disabled={!valid || busy}>Save</button>
      <button type="button" className="btn px-2 py-1 text-xs" disabled={busy} onClick={() => { onSet(null); setEditing(false); }}>Keep forever</button>
      {policy && (
        <button type="button" className="btn px-2 py-1 text-xs" disabled={busy} onClick={() => { onClear(); setEditing(false); }}>Use default</button>
      )}
      <button type="button" className="text-xs text-muted underline" onClick={() => setEditing(false)}>Cancel</button>
    </form>
  );
}

function AddOverride({ kind, label, connectors, busy, onAdd }: { kind: string; label: string; connectors: Conn[]; busy: boolean; onAdd: (cid: string, days: number | null) => void }) {
  const [open, setOpen] = useState(false);
  const [cid, setCid] = useState("");
  const [days, setDays] = useState("");
  if (connectors.length === 0) return null;
  if (!open)
    return (
      <button type="button" className="mt-1 text-xs text-accent underline" onClick={() => setOpen(true)} aria-label={`Add a connector override for ${label.toLowerCase()}`}>
        add override
      </button>
    );
  const n = Number(days);
  const valid = !!cid && (days.trim() === "" || (Number.isFinite(n) && n >= 0));
  return (
    <form
      className="mt-1 flex flex-wrap items-center gap-1.5"
      onSubmit={(e) => {
        e.preventDefault();
        if (!valid) return;
        onAdd(cid, days.trim() === "" ? null : n);
        setOpen(false);
        setCid("");
        setDays("");
      }}
    >
      <label className="sr-only" htmlFor={`ov-c-${kind}`}>Connector</label>
      <select id={`ov-c-${kind}`} className="input w-36 py-1 text-xs" value={cid} onChange={(e) => setCid(e.target.value)}>
        <option value="">Connector…</option>
        {connectors.map((c) => (
          <option key={c.id} value={c.id}>{c.name}</option>
        ))}
      </select>
      <label className="sr-only" htmlFor={`ov-d-${kind}`}>Days (empty keeps forever)</label>
      <input id={`ov-d-${kind}`} type="number" min={0} step="any" className="input w-20 py-1 text-xs" placeholder="forever" value={days} onChange={(e) => setDays(e.target.value)} />
      <button type="submit" className="btn px-2 py-1 text-xs" disabled={!valid || busy}>Add</button>
      <button type="button" className="text-xs text-muted underline" onClick={() => setOpen(false)}>Cancel</button>
    </form>
  );
}

export function LegalHold({ report, manage, nameOf, connectors }: { report: RetentionReport; manage: boolean; nameOf: (id: string) => string; connectors: Conn[] }) {
  const { put, clear } = useRetentionWrite();
  const holds = report.policies.filter((p) => p.kind === "legal_hold");
  const workspace = holds.find((h) => !h.connector_id);
  const perConn = holds.filter((h) => h.connector_id);
  const [ask, setAsk] = useState<{ on: boolean; connector: string | null } | null>(null);
  const [pick, setPick] = useState("");
  const target = (c: string | null) => (c ? nameOf(c) : "the whole workspace");
  const apply = () => {
    if (!ask) return;
    if (ask.on) put.mutate({ kind: "legal_hold", connector_id: ask.connector, days: null });
    else clear.mutate({ kind: "legal_hold", connector_id: ask.connector });
    setAsk(null);
    setPick("");
  };
  return (
    <div className={`card space-y-3 p-4 ${holds.length ? "border-warn/50" : ""}`} aria-label="Legal hold" role="region">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="font-semibold">Legal hold</h3>
          <p className="text-sm text-muted">While a hold is on, retention deletes nothing in its scope. Use it when litigation or an investigation requires you to preserve data.</p>
        </div>
        {workspace ? <Badge tone="warn">workspace on hold</Badge> : perConn.length ? <Badge tone="warn">{perConn.length} connector hold{perConn.length === 1 ? "" : "s"}</Badge> : <Badge>no hold</Badge>}
      </div>
      <ul className="space-y-1.5 text-sm">
        <li className="flex flex-wrap items-center gap-2">
          <span className="w-44">Whole workspace</span>
          <span className={workspace ? "font-medium text-warn" : "text-muted"}>{workspace ? `on since ${fmtTime(workspace.updated_at ?? null)}` : "off"}</span>
          {manage && (
            <button type="button" className="btn px-2 py-1 text-xs" onClick={() => setAsk({ on: !workspace, connector: null })}>
              {workspace ? "Release" : "Place hold"}
            </button>
          )}
        </li>
        {perConn.map((h) => (
          <li key={h.connector_id} className="flex flex-wrap items-center gap-2">
            <span className="w-44 truncate">{nameOf(h.connector_id!)}</span>
            <span className="font-medium text-warn">on{h.updated_at ? ` since ${fmtTime(h.updated_at)}` : ""}</span>
            {manage && (
              <button type="button" className="btn px-2 py-1 text-xs" onClick={() => setAsk({ on: false, connector: h.connector_id })}>
                Release
              </button>
            )}
          </li>
        ))}
      </ul>
      {manage && !workspace && connectors.length > 0 && (
        <div className="flex flex-wrap items-end gap-2">
          <div className="w-56">
            <label htmlFor="lh-conn" className="label">Hold one connector</label>
            <select id="lh-conn" className="input" value={pick} onChange={(e) => setPick(e.target.value)}>
              <option value="">Choose…</option>
              {connectors.filter((c) => !perConn.some((h) => h.connector_id === c.id)).map((c) => (
                <option key={c.id} value={c.id}>{c.name}</option>
              ))}
            </select>
          </div>
          <button type="button" className="btn" disabled={!pick} onClick={() => setAsk({ on: true, connector: pick })}>
            Place hold
          </button>
        </div>
      )}
      {ask && (
        <div role="group" aria-label="Confirm legal hold change" className="rounded-md border border-warn/40 bg-warn/5 p-3 text-sm">
          <p>
            {ask.on
              ? `Place a legal hold on ${target(ask.connector)}? Retention stops deleting anything there until the hold is released.`
              : `Release the legal hold on ${target(ask.connector)}? Retention resumes and may delete data that is past its retention period at once.`}
          </p>
          <div className="mt-2 flex gap-2">
            <button type="button" className={`btn ${ask.on ? "btn-primary" : "btn-danger"}`} onClick={apply} disabled={put.isPending || clear.isPending}>
              {ask.on ? "Place hold" : "Release hold"}
            </button>
            <button type="button" className="btn" onClick={() => setAsk(null)}>
              Cancel
            </button>
          </div>
        </div>
      )}
      <ErrorNote error={put.error ?? clear.error} />
    </div>
  );
}
