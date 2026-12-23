"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Fragment, useState } from "react";
import { ErrorNote, PageTitle, Section } from "@/components/ui";
import { accessHref, BROAD_LABEL, DECISION_LABEL, fmtTime, pct, qs } from "@/lib/admin";
import type { AccessDocument, AccessExplain, AccessPath, AccessPrincipal, AccessProbe, AclEntry, Audience, ProbeList } from "@/lib/admin-types";
import { api } from "@/lib/api";
import { relativeTime } from "@/lib/connectors";
import { Badge, Bar, ConfirmInline, DataTable, Empty, Loading, Note, OffsetPager, SourceLink, Th } from "./bits";
import { DocumentPicker, PersonPicker, principalLabel } from "./Picker";

const userFromParam = (u: string): AccessPrincipal => ({ key: u.includes(":") ? u : `user:${u}`, kind: "user", display_name: null });
const docFromParam = (d: string): AccessDocument => ({ doc_id: d, title: null, uri: null, connector_id: null, connector_name: null });


export function AccessScreen() {
  const params = useSearchParams();
  const router = useRouter();
  const path = usePathname();
  const pu = params.get("user");
  const pd = params.get("doc");
  const [user, setUser] = useState<AccessPrincipal | null>(pu ? userFromParam(pu) : null);
  const [doc, setDoc] = useState<AccessDocument | null>(pd ? docFromParam(pd) : null);
  // The pair being explained; a deep link with both runs at once.
  const [asked, setAsked] = useState<{ user: string; doc: string } | null>(pu && pd ? { user: userFromParam(pu).key, doc: pd } : null);
  const [audienceDoc, setAudienceDoc] = useState<string | null>(pd && !pu ? pd : null);
  const explain = useQuery({
    queryKey: ["admin", "explain", asked],
    queryFn: () => api.accessExplain(asked!.user, asked!.doc),
    enabled: !!asked,
  });
  // Fill in the title of a deep-linked document once the explanation names it.
  const shownDoc = doc && !doc.title && explain.data?.document.doc_id === doc.doc_id ? explain.data.document : doc;

  return (
    <>
      <PageTitle sub="Check why a person can or cannot see a document, see everyone who can, and keep probes that catch leaks after every sync.">
        Access review
      </PageTitle>
      <div className="space-y-10">
        <Section title="Why can this person see this document?" sub="Pick a person and a document. The answer follows the same permission check that search and chat use.">
          <form
            className="card grid gap-3 p-4 md:grid-cols-[1fr_1fr_auto]"
            aria-label="Explain access"
            onSubmit={(e) => {
              e.preventDefault();
              if (!user || !doc) return;
              setAsked({ user: user.key, doc: doc.doc_id });
              router.replace(`${path}${qs({ user: user.key.replace(/^user:/, ""), doc: doc.doc_id })}`, { scroll: false });
            }}
          >
            <PersonPicker id="ax-user" value={user} onChange={setUser} />
            <DocumentPicker id="ax-doc" value={shownDoc} onChange={setDoc} />
            <div className="flex items-end gap-2">
              <button type="submit" className="btn btn-primary" disabled={!user || !doc || explain.isFetching}>
                {explain.isFetching ? "Checking…" : "Explain"}
              </button>
              {doc && (
                <button type="button" className="btn" onClick={() => setAudienceDoc(doc.doc_id)} title="List everyone who can see this document">
                  Who can see it?
                </button>
              )}
            </div>
          </form>
          <div aria-live="polite" className="mt-4">
            <ErrorNote error={explain.error} />
            {explain.data && <ExplainResult x={explain.data} />}
          </div>
        </Section>

        <Section title="Who can see this document?" sub="Everyone whose permissions reach the document, and through which entries.">
          {audienceDoc ? (
            <AudiencePanel docId={audienceDoc} />
          ) : (
            <Empty>
              {shownDoc
                ? `Choose “Who can see it?” above to list everyone who can see “${shownDoc.title ?? shownDoc.doc_id}”.`
                : "Pick a document above and choose “Who can see it?”."}{" "}
              Reviewing an audience is recorded in the audit log.
            </Empty>
          )}
        </Section>

        <Section title="Access probes" sub="A probe is a pair whose answer you know, for example “a contractor must never see payroll”. Run them after any sharing or directory change; a failing probe is a leak or a broken grant.">
          <Probes />
        </Section>
      </div>
    </>
  );
}

// ---------- explain ----------

export function ExplainResult({ x }: { x: AccessExplain }) {
  const name = x.user.display_name ?? x.user.email ?? x.user.key.replace(/^user:/, "");
  return (
    <div className="space-y-5" data-testid="explain-result">
      <VerdictBanner x={x} name={name} />
      {x.consistent === false && (
        <Note tone="warn">
          <span className="text-warn">
            This explanation does not match the authoritative permission check. The authoritative answer is: {x.visible ? "visible" : "not visible"}. Report this to support.
          </span>
        </Note>
      )}
      <div>
        <h3 className="mb-2 text-sm font-semibold">How the permissions connect</h3>
        <PathList paths={x.paths} name={name} visible={x.visible} />
      </div>
      <div className="grid gap-4 md:grid-cols-2">
        <AclList title="Allow entries" effect="allow" entries={x.allow} />
        <AclList title="Deny entries" effect="deny" entries={x.deny} />
      </div>
    </div>
  );
}

export function VerdictBanner({ x, name }: { x: AccessExplain; name: string }) {
  const tone = x.visible ? "border-ok/50 bg-ok/5" : "border-bad/50 bg-bad/5";
  return (
    <div data-testid="verdict" data-visible={x.visible ? "true" : "false"} className={`rounded-lg border p-4 ${tone}`}>
      <div className="flex flex-wrap items-start gap-3">
        <span aria-hidden className={`mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-full ${x.visible ? "bg-ok/15 text-ok" : "bg-bad/15 text-bad"}`}>
          {x.visible ? (
            <svg width="18" height="18" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6">
              <path d="M1.5 8s2.5-4.5 6.5-4.5S14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8z" />
              <circle cx="8" cy="8" r="2" />
            </svg>
          ) : (
            <svg width="18" height="18" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6">
              <path d="M2 2l12 12M6.6 3.7A6.8 6.8 0 0 1 8 3.5c4 0 6.5 4.5 6.5 4.5a12 12 0 0 1-2 2.6M4 5.2A11.6 11.6 0 0 0 1.5 8S4 12.5 8 12.5c1 0 1.9-.3 2.7-.7" />
            </svg>
          )}
        </span>
        <div className="min-w-0 flex-1">
          <p className={`text-base font-semibold ${x.visible ? "text-ok" : "text-bad"}`}>
            {name} {x.visible ? "can see" : "cannot see"} “{x.document.title ?? x.document.doc_id}”
          </p>
          <p className="mt-0.5 text-sm">{x.summary}</p>
          <div className="mt-2 flex flex-wrap items-center gap-1.5">
            <Badge tone={x.visible ? "ok" : "bad"}>{DECISION_LABEL[x.decision] ?? x.decision}</Badge>
            {x.document.connector_name && <Badge>{x.document.connector_name}</Badge>}
            {!x.user.known && <Badge tone="warn" title="No person with this key exists in the directory or among accounts">unknown person</Badge>}
            {x.user.known && x.user.has_account === false && <Badge>no account yet</Badge>}
            {x.user.state === "inactive" && <Badge tone="warn">inactive</Badge>}
            {x.user.role && <Badge>{x.user.role.replace(/_/g, " ")}</Badge>}
            {x.document.deleted && <Badge tone="warn">deleted</Badge>}
            {x.asker_can_see !== undefined && (
              <span className="text-xs text-muted">{x.asker_can_see ? "You can see this document too." : "You cannot open this document yourself."}</span>
            )}
          </div>
          <div className="mt-2">
            <SourceLink uri={x.document.uri} />
          </div>
        </div>
      </div>
    </div>
  );
}

const SPECIAL_TEXT: Record<string, string> = {
  public: "Shared with everyone: every member of the workspace gets it",
  domain: "Shared with a whole domain: everyone with a verified address there gets it",
};

export function PathList({ paths, name, visible }: { paths: AccessPath[]; name: string; visible: boolean }) {
  if (paths.length === 0)
    return (
      <Empty>
        No path connects {name} to any entry in this document&apos;s permissions{visible ? "." : ", so nothing grants access."}
      </Empty>
    );
  return (
    <ul className="space-y-2">
      {paths.map((p, i) => (
        <li key={`${p.effect}-${p.key}-${i}`} className="card p-3">
          <PathChain path={p} index={i + 1} />
        </li>
      ))}
    </ul>
  );
}

export function PathChain({ path, index }: { path: AccessPath; index: number }) {
  const allow = path.effect === "allow";
  const hops = path.via.length ? path.via : [{ key: path.key, display_name: null, kind: "group", source: null }];
  return (
    <ol aria-label={`Path ${index}: ${path.effect} through ${hops.map((h) => h.display_name ?? h.key).join(", then ")}`} className="flex flex-wrap items-center gap-1.5 text-sm" data-testid="path-chain">
      {hops.map((h, i) => {
        const last = i === hops.length - 1;
        return (
          <Fragment key={`${h.key}-${i}`}>
            <li
              className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-1 ${
                last ? (allow ? "border-ok/50 bg-ok/5" : "border-bad/50 bg-bad/5") : "border-border bg-surface"
              }`}
            >
              <span className="chip">{h.kind}</span>
              <span className="font-medium" title={h.key}>{h.display_name ?? h.key.replace(/^(user|group):/, "")}</span>
              {h.source && i > 0 && <span className="text-[11px] text-muted">via {h.source}</span>}
            </li>
            <li aria-hidden className="text-muted">
              →
            </li>
          </Fragment>
        );
      })}
      <li className={`rounded-md px-2 py-1 text-xs font-semibold uppercase tracking-wide ${allow ? "bg-ok/15 text-ok" : "bg-bad/15 text-bad"}`}>
        {allow ? "allow" : "deny"} entry
      </li>
      {path.special && <li className="w-full text-xs text-muted">{SPECIAL_TEXT[path.special] ?? path.special}.</li>}
    </ol>
  );
}

export function AclList({ title, effect, entries }: { title: string; effect: "allow" | "deny"; entries: AclEntry[] }) {
  return (
    <div>
      <h3 className="mb-2 text-sm font-semibold">
        {title} <span className="font-normal text-muted">({entries.length})</span>
      </h3>
      {entries.length === 0 ? (
        <p className="card p-3 text-sm text-muted">{effect === "allow" ? "No allow entries: nobody can see this document." : "No deny entries."}</p>
      ) : (
        <ul className="card divide-y divide-border" aria-label={title}>
          {entries.map((e) => (
            <li
              key={e.key}
              data-matched={e.matched ? "true" : "false"}
              className={`flex items-center gap-1.5 px-3 py-2 text-sm ${e.matched ? (effect === "allow" ? "bg-ok/10" : "bg-bad/10") : ""}`}
            >
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium">{e.display_name ?? e.key.replace(/^(user|group):/, "")}</span>
                {e.display_name && <span className="block truncate font-mono text-[11px] text-muted" title={e.key}>{e.key}</span>}
              </span>
              <span className="chip">{e.kind}</span>
              {typeof e.reach === "number" && <span className="whitespace-nowrap text-xs text-muted tabular-nums" title="People holding this entry">{e.reach} {e.reach === 1 ? "person" : "people"}</span>}
              {e.broad && <Badge tone="warn" title="Reaches most of the company">{BROAD_LABEL[e.broad] ?? e.broad}</Badge>}
              {!e.resolved && <Badge title="No directory sync or sign-in has created this yet; it grants nothing">unresolved</Badge>}
              {e.matched && (
                <Badge tone={effect === "allow" ? "ok" : "bad"}>
                  matches<span className="sr-only"> this person</span>
                </Badge>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// ---------- audience ----------

const PAGE = 25;

export function AudiencePanel({ docId }: { docId: string }) {
  const [offset, setOffset] = useState(0);
  const [prevDoc, setPrevDoc] = useState(docId);
  if (prevDoc !== docId) {
    setPrevDoc(docId);
    setOffset(0);
  }
  const q = useQuery({ queryKey: ["admin", "audience", docId, offset], queryFn: () => api.accessAudience(docId, offset, PAGE) });
  return (
    <div aria-live="polite">
      <ErrorNote error={q.error} />
      {q.isPending && <Loading />}
      {q.data && <AudienceView a={q.data} offset={offset} onPage={setOffset} />}
    </div>
  );
}

export function AudienceView({ a, offset, onPage }: { a: Audience; offset: number; onPage: (o: number) => void }) {
  const tone = a.ratio >= 0.5 ? "bad" : a.ratio >= 0.25 ? "warn" : "ok";
  return (
    <div className="space-y-4" data-testid="audience">
      <div className="card flex flex-wrap items-center gap-x-6 gap-y-2 p-4">
        <div className="min-w-0 flex-1">
          <p className="font-medium">{a.document.title ?? a.document.doc_id}</p>
          <p className="text-xs text-muted">{a.document.connector_name}</p>
          <SourceLink uri={a.document.uri} />
        </div>
        <div className="text-right">
          <p className="text-lg font-semibold tabular-nums">
            {a.count} <span className="text-sm font-normal text-muted">of {a.population} people</span>
          </p>
          <div className="flex items-center justify-end gap-2 text-xs">
            <Bar value={a.ratio} max={1} tone={tone} className="w-32" />
            <span className="tabular-nums">{pct(a.ratio)}</span>
          </div>
        </div>
        <Link href={`/admin/oversharing`} className="text-xs text-accent underline">
          Oversharing report
        </Link>
      </div>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,5fr)_minmax(0,6fr)]">
        <div>
          <h3 className="mb-2 text-sm font-semibold">Entries that grant or block it</h3>
          {a.grants.length === 0 ? (
            <Empty>This document has no permission entries, so nobody can see it.</Empty>
          ) : (
            <DataTable caption="Permission entries and how many people each reaches" head={<><Th>Entry</Th><Th>Effect</Th><Th right>Reach</Th></>}>
              {a.grants.map((g) => (
                <tr key={`${g.effect}-${g.key}`} className="border-t border-border align-top">
                  <td className="px-3 py-2">
                    <div className="font-medium">{g.display_name ?? g.key.replace(/^(user|group):/, "")}</div>
                    <div className="flex flex-wrap items-center gap-1">
                      <span className="font-mono text-[11px] text-muted">{g.key}</span>
                      {g.broad && <Badge tone="warn">{BROAD_LABEL[g.broad] ?? g.broad}</Badge>}
                      {!g.resolved && <Badge>unresolved</Badge>}
                    </div>
                  </td>
                  <td className="px-3 py-2">{g.effect === "deny" ? <Badge tone="bad">deny</Badge> : <Badge tone="ok">allow</Badge>}</td>
                  <td className="px-3 py-2 text-right tabular-nums">{g.reach}</td>
                </tr>
              ))}
            </DataTable>
          )}
        </div>
        <div>
          <h3 className="mb-2 text-sm font-semibold">People who can see it</h3>
          {a.users.length === 0 ? (
            <Empty>Nobody can see this document.</Empty>
          ) : (
            <>
              <DataTable caption="People who can see the document" head={<><Th>Person</Th><Th>Account</Th><Th right>Explain</Th></>}>
                {a.users.map((u) => (
                  <tr key={u.key} className="border-t border-border">
                    <td className="px-3 py-1.5">
                      {u.email ?? u.key.replace(/^user:/, "")}
                      {u.display_name && <span className="ml-2 text-xs text-muted">{u.display_name}</span>}
                    </td>
                    <td className="px-3 py-1.5">{u.has_account ? <span className="text-xs text-muted">signed up</span> : <Badge>directory only</Badge>}</td>
                    <td className="px-3 py-1.5 text-right">
                      <Link href={accessHref(u.email ?? u.key, a.document.doc_id)} className="text-xs text-accent underline">
                        Why?
                      </Link>
                    </td>
                  </tr>
                ))}
              </DataTable>
              <OffsetPager offset={offset} limit={PAGE} next={a.next_offset} total={a.count} onChange={onPage} label="People pages" />
            </>
          )}
        </div>
      </div>
    </div>
  );
}

// ---------- probes ----------

function Probes() {
  const qc = useQueryClient();
  const list = useQuery({ queryKey: ["admin", "probes"], queryFn: api.probes });
  const set = (d: ProbeList) => qc.setQueryData(["admin", "probes"], d);
  const runAll = useMutation({ mutationFn: api.runProbes, onSuccess: set });
  const [confirm, setConfirm] = useState<string | null>(null);
  const del = useMutation({
    mutationFn: (id: string) => api.deleteProbe(id),
    onSuccess: () => {
      setConfirm(null);
      qc.invalidateQueries({ queryKey: ["admin", "probes"] });
    },
  });
  return (
    <div className="space-y-3">
      <AddProbe onAdded={() => qc.invalidateQueries({ queryKey: ["admin", "probes"] })} />
      <ErrorNote error={list.error ?? runAll.error ?? del.error} />
      {list.isPending && <Loading />}
      {list.data && (
        <ProbesView
          data={list.data}
          running={runAll.isPending}
          onRun={() => runAll.mutate()}
          confirm={confirm}
          deleting={del.isPending ? del.variables : null}
          onAsk={setConfirm}
          onDelete={(id) => del.mutate(id)}
        />
      )}
    </div>
  );
}

export function ProbesView({
  data,
  running,
  onRun,
  confirm,
  deleting,
  onAsk,
  onDelete,
}: {
  data: ProbeList;
  running: boolean;
  onRun: () => void;
  confirm: string | null;
  deleting: string | null | undefined;
  onAsk: (id: string | null) => void;
  onDelete: (id: string) => void;
}) {
  return (
    <>
      <div className="flex flex-wrap items-center gap-2" role="status" aria-live="polite">
        <Badge tone={data.failed ? "bad" : "muted"}>{data.failed} failing</Badge>
        <Badge tone="ok">{data.passed} passing</Badge>
        {data.unchecked > 0 && <Badge>{data.unchecked} not run</Badge>}
        <button type="button" className="btn ml-auto" onClick={onRun} disabled={running || data.items.length === 0}>
          {running ? "Running probes…" : "Run all probes"}
        </button>
      </div>
      {data.items.length === 0 ? (
        <Empty>No probes yet. Add one above for each pair you are sure about, such as a contractor and a payroll file, and run them after every change.</Empty>
      ) : (
        <DataTable
          caption="Access probes"
          head={
            <>
              <Th>Result</Th>
              <Th>Person</Th>
              <Th>Document</Th>
              <Th>Expected</Th>
              <Th>Checked</Th>
              <Th right>Actions</Th>
            </>
          }
        >
          {data.items.map((p) => (
            <ProbeRow
              key={p.id}
              p={p}
              confirming={confirm === p.id}
              busy={deleting === p.id}
              onAsk={() => onAsk(p.id)}
              onCancel={() => onAsk(null)}
              onDelete={() => onDelete(p.id)}
            />
          ))}
        </DataTable>
      )}
    </>
  );
}

export function ProbeResult({ p }: { p: Pick<AccessProbe, "last_result" | "last_visible" | "expect"> }) {
  if (p.last_result === "pass") return <Badge tone="ok">pass</Badge>;
  if (p.last_result === "fail")
    return (
      <Badge tone="bad" title={p.expect === "deny" ? "The person can see a document they must not see" : "The person cannot see a document they need"}>
        {p.expect === "deny" ? "fail · leak" : "fail · blocked"}
      </Badge>
    );
  if (p.last_result === "error") return <Badge tone="warn">error</Badge>;
  return <Badge>not run</Badge>;
}

function ProbeRow(p: { p: AccessProbe; confirming: boolean; busy: boolean; onAsk: () => void; onCancel: () => void; onDelete: () => void }) {
  const x = p.p;
  const email = x.user_key.replace(/^user:/, "");
  return (
    <tr className={`border-t border-border align-top ${x.last_result === "fail" ? "bg-bad/5" : ""}`}>
      <td className="px-3 py-2">
        <ProbeResult p={x} />
      </td>
      <td className="px-3 py-2">{email}</td>
      <td className="px-3 py-2">
        {x.doc_title ?? <span className="font-mono text-xs">{x.doc_id}</span>}
        {x.note && <div className="text-xs text-muted">{x.note}</div>}
      </td>
      <td className="whitespace-nowrap px-3 py-2 text-xs">{x.expect === "deny" ? "must not see" : "must see"}</td>
      <td className="whitespace-nowrap px-3 py-2 text-xs text-muted" title={fmtTime(x.last_checked_at)}>
        {x.last_checked_at ? relativeTime(x.last_checked_at) : "never"}
        {x.last_visible !== null && <div>{x.last_visible ? "was visible" : "was hidden"}</div>}
      </td>
      <td className="px-3 py-2 text-right">
        {p.confirming ? (
          <ConfirmInline text="Delete this probe?" yes="Yes, delete" busy={p.busy} busyLabel="Deleting…" onYes={p.onDelete} onCancel={p.onCancel} label={`Confirm deleting the probe for ${email}`} />
        ) : (
          <span className="inline-flex gap-2">
            <Link href={accessHref(email, x.doc_id)} className="btn" aria-label={`Explain ${email} and ${x.doc_title ?? x.doc_id}`}>
              Explain
            </Link>
            <button type="button" className="btn btn-danger" onClick={p.onAsk} aria-label={`Delete the probe for ${email}`}>
              Delete
            </button>
          </span>
        )}
      </td>
    </tr>
  );
}

function AddProbe({ onAdded }: { onAdded: () => void }) {
  const [user, setUser] = useState<AccessPrincipal | null>(null);
  const [doc, setDoc] = useState<AccessDocument | null>(null);
  const [expect, setExpect] = useState<"deny" | "allow">("deny");
  const [note, setNote] = useState("");
  const add = useMutation({
    mutationFn: () => api.addProbe({ user: user!.key.replace(/^user:/, ""), doc_id: doc!.doc_id, expect, note: note.trim() || undefined }),
    onSuccess: () => {
      setUser(null);
      setDoc(null);
      setNote("");
      onAdded();
    },
  });
  return (
    <form
      className="card grid gap-3 p-4 md:grid-cols-[1fr_1fr_9rem]"
      aria-label="Add a probe"
      onSubmit={(e) => {
        e.preventDefault();
        if (user && doc) add.mutate();
      }}
    >
      <PersonPicker id="pr-user" value={user} onChange={setUser} />
      <DocumentPicker id="pr-doc" value={doc} onChange={setDoc} />
      <div>
        <label htmlFor="pr-expect" className="label">Expected</label>
        <select id="pr-expect" className="input" value={expect} onChange={(e) => setExpect(e.target.value as "deny" | "allow")}>
          <option value="deny">must not see</option>
          <option value="allow">must see</option>
        </select>
      </div>
      <div className="md:col-span-2">
        <label htmlFor="pr-note" className="label">
          Note <span className="font-normal">(optional)</span>
        </label>
        <input id="pr-note" className="input" placeholder="Why this pair matters" value={note} onChange={(e) => setNote(e.target.value)} />
      </div>
      <div className="flex items-end">
        <button type="submit" className="btn btn-primary w-full justify-center" disabled={!user || !doc || add.isPending}>
          {add.isPending ? "Adding…" : "Add probe"}
        </button>
      </div>
      {add.error && (
        <div className="md:col-span-3">
          <ErrorNote error={add.error} />
        </div>
      )}
      {user && doc && !add.isPending && (
        <p className="text-xs text-muted md:col-span-3">
          Probe: {principalLabel(user)} {expect === "deny" ? "must not see" : "must see"} “{doc.title ?? doc.doc_id}”. It is checked once when added.
        </p>
      )}
    </form>
  );
}
