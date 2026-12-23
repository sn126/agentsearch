"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useEffect, useState } from "react";
import { useMe } from "@/components/ScopeGate";
import { ErrorNote, PageTitle, Section } from "@/components/ui";
import { can, doctorErrorText, fmtTime, probeLabel, roleOf } from "@/lib/admin";
import type { DoctorResult, DoctorRun, ModelInfo, ModelRoute, ModelsReport } from "@/lib/admin-types";
import { api, ApiError } from "@/lib/api";
import { relativeTime } from "@/lib/connectors";
import { Badge, DataTable, Empty, Loading, Note, Th } from "./bits";

export function ModelsScreen() {
  const me = useMe();
  const q = useQuery({ queryKey: ["admin", "models"], queryFn: api.models });
  const manage = can(roleOf(me.data), "models.manage");
  return (
    <>
      <PageTitle sub="Which model answers each stage at each tier, and whether each model passed its capability check (the doctor).">Models</PageTitle>
      <ErrorNote error={q.error} />
      {q.isPending && <Loading />}
      {q.data && <ModelsView report={q.data} manage={manage} />}
    </>
  );
}

export function ModelsView({ report, manage }: { report: ModelsReport; manage: boolean }) {
  if (report.error)
    return (
      <div role="alert" data-testid="models-error" className="rounded-md border border-bad/40 bg-bad/5 px-3 py-2 text-sm text-bad">
        <p className="font-medium">The deployment&apos;s model routing was refused, so no model can answer.</p>
        <p className="mt-0.5 font-mono text-xs">{report.error}</p>
        <p className="mt-1 text-xs text-muted">Fix the model settings in the deployment configuration and restart the API.</p>
      </div>
    );
  return (
    <div className="space-y-8">
      <ModelsSummary report={report} />
      <Section title="Routing" sub="Rows are pipeline stages, columns are the tiers people pick when they ask. T1 is the strongest model class, T3 the weakest.">
        <RoutingTable report={report} />
      </Section>
      <Section title="Models" sub="Declared tier comes from the deployment's model list; the doctor measures what the model can actually do.">
        <ModelList report={report} manage={manage} />
      </Section>
      {report.endpoints && report.endpoints.length > 0 && (
        <Section title="Endpoints" sub="Where model calls go. Local endpoints run inside your network.">
          <DataTable caption="Model endpoints" head={<><Th>Endpoint</Th><Th>Provider</Th><Th>Where</Th><Th>Data residency</Th></>}>
            {report.endpoints.map((e) => (
              <tr key={e.name} className="border-t border-border">
                <td className="px-3 py-2 font-mono text-xs">{e.name}</td>
                <td className="px-3 py-2">{e.provider ?? "unknown"}{e.platform && <span className="text-muted"> · {e.platform}</span>}</td>
                <td className="px-3 py-2">{e.local ? <Badge tone="ok">local{e.host ? ` · ${e.host}` : ""}</Badge> : <Badge>hosted</Badge>}</td>
                <td className="px-3 py-2 text-muted">{e.residency ?? "not set"}</td>
              </tr>
            ))}
          </DataTable>
        </Section>
      )}
    </div>
  );
}

export function ModelsSummary({ report }: { report: ModelsReport }) {
  const problems = report.problems ?? [];
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-stretch gap-3">
        <div
          data-testid="local-only"
          className={`card flex min-w-64 flex-1 items-center gap-3 px-4 py-3 ${report.local_models_only ? "border-ok/50 bg-ok/5" : ""}`}
        >
          <span aria-hidden className={`h-2.5 w-2.5 shrink-0 rounded-full ${report.local_models_only ? "bg-ok" : "bg-warn"}`} />
          <div>
            <p className="font-semibold">{report.local_models_only ? "Local models only" : "Hosted models allowed"}</p>
            <p className="text-xs text-muted">
              {report.local_models_only
                ? "Every stage runs on endpoints inside your network; no document text goes to a model provider."
                : "Some stages may send document text to a hosted model provider. Turn on local-only in the deployment to prevent it."}
            </p>
          </div>
        </div>
        <dl className="card grid min-w-56 grid-cols-[auto_1fr] gap-x-4 gap-y-1 px-4 py-3 text-sm">
          <dt className="text-muted">Preset</dt>
          <dd className="font-mono text-xs leading-5">{report.preset ?? "custom"}</dd>
          <dt className="text-muted">Pinned model</dt>
          <dd className="font-mono text-xs leading-5">{report.pinned ?? "none"}</dd>
          <dt className="text-muted">Doctor</dt>
          <dd className="text-xs leading-5">
            {!report.doctor?.enabled ? "turned off" : report.doctor.running ? `running on ${report.doctor.running}` : "ready"}
          </dd>
        </dl>
      </div>
      {problems.length > 0 ? (
        <div role="alert" className="rounded-md border border-warn/40 bg-warn/5 px-3 py-2 text-sm">
          <p className="font-medium text-warn">
            {problems.length} routing problem{problems.length === 1 ? "" : "s"}: a stage would use a model weaker than it needs.
          </p>
          <ul className="mt-1 list-disc space-y-0.5 pl-5 text-xs">
            {problems.map((p) => (
              <li key={p} className="font-mono">{p}</li>
            ))}
          </ul>
        </div>
      ) : (
        <Note tone="ok">
          <span className="text-ok">No routing problems.</span> <span className="text-muted">Every stage uses a model at or above the tier it needs.</span>
        </Note>
      )}
    </div>
  );
}

export function RoutingTable({ report }: { report: ModelsReport }) {
  const byCell = new Map(report.routes.map((r) => [`${r.stage}/${r.tier}`, r]));
  if (report.routes.length === 0) return <Empty>No routes are configured. Check the deployment&apos;s model settings.</Empty>;
  return (
    <>
      <div className="card overflow-x-auto">
        <table className="w-full text-sm" data-testid="routing-table">
          <caption className="sr-only">Model used for each stage and tier</caption>
          <thead className="text-left text-xs text-muted">
            <tr>
              <th scope="col" className="px-3 py-2 font-medium">Stage</th>
              {report.tiers.map((t) => (
                <th key={t} scope="col" className="px-3 py-2 font-medium">{t}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {report.stages.map((s) => (
              <tr key={s} className="border-t border-border">
                <th scope="row" className="px-3 py-2 text-left font-medium">{s}</th>
                {report.tiers.map((t) => (
                  <RouteCell key={t} r={byCell.get(`${s}/${t}`)} />
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-2 text-xs text-muted">
        <span className="mr-1 inline-block h-2 w-2 rounded-sm bg-bad/40 align-middle" aria-hidden /> highlighted cells use a model below the stage&apos;s minimum tier.{" "}
        <Badge tone="ok">local</Badge> runs inside your network.
      </p>
    </>
  );
}

export function RouteCell({ r }: { r: ModelRoute | undefined }) {
  if (!r) return <td className="px-3 py-2 text-xs text-muted">not routed</td>;
  return (
    <td data-ok={r.ok ? "true" : "false"} className={`px-3 py-2 align-top ${r.ok ? "" : "bg-bad/10"}`}>
      <div className="font-mono text-xs" title={`${r.model} on ${r.endpoint ?? "default endpoint"}`}>{r.model}</div>
      <div className="mt-0.5 flex flex-wrap items-center gap-1">
        <Badge tone={r.ok ? "muted" : "bad"} title={r.min_tier ? `Stage needs ${r.min_tier} or stronger` : undefined}>
          {r.model_tier ?? "tier ?"}
          {!r.ok && r.min_tier ? ` < ${r.min_tier}` : ""}
        </Badge>
        {r.local && <Badge tone="ok">local</Badge>}
        {r.effort && <Badge>effort {r.effort}</Badge>}
      </div>
      {!r.ok && <span className="sr-only">Problem: model tier below the minimum for this stage.</span>}
    </td>
  );
}

function TierCell({ m }: { m: ModelInfo }) {
  const changed = m.effective_tier && m.declared_tier && m.effective_tier !== m.declared_tier;
  return (
    <div className="space-y-0.5 text-xs">
      <div>
        declared <span className="font-mono">{m.declared_tier ?? "?"}</span>
      </div>
      <div className={changed ? "text-warn" : ""}>
        effective <span className="font-mono font-semibold">{m.effective_tier ?? "?"}</span>
      </div>
      {m.below_declared && <Badge tone="warn">below declared</Badge>}
    </div>
  );
}

export function DoctorSummary({ d }: { d: DoctorResult | null }) {
  if (!d) return <span className="text-xs text-muted">Not checked yet</span>;
  const probes = Object.entries(d.probes ?? {});
  return (
    <div className="space-y-1">
      <div className="flex flex-wrap gap-1" aria-label="Probe results">
        {probes.map(([k, ok]) => (
          <Badge key={k} tone={ok ? "ok" : "bad"}>
            <span aria-hidden>{ok ? "✓" : "✕"}</span>&nbsp;{probeLabel(k)}
            <span className="sr-only">{ok ? " passed" : " failed"}</span>
          </Badge>
        ))}
      </div>
      {d.reasons?.length > 0 && (
        <ul className="list-disc space-y-0.5 pl-4 text-xs text-muted">
          {d.reasons.map((r) => (
            <li key={r}>{r}</li>
          ))}
        </ul>
      )}
      <p className="text-xs text-muted">
        Measured {d.tier ? <>as <span className="font-mono">{d.tier}</span> </> : ""}
        <span title={fmtTime(d.at)}>{relativeTime(d.at)}</span>
      </p>
    </div>
  );
}

function ModelList({ report, manage }: { report: ModelsReport; manage: boolean }) {
  const [open, setOpen] = useState<string | null>(null);
  if (report.models.length === 0) return <Empty>No models are configured.</Empty>;
  const disabled = !report.doctor?.enabled ? "The doctor is turned off for this deployment." : report.doctor.running ? `The doctor is already running on ${report.doctor.running}.` : null;
  return (
    <DataTable
      caption="Configured models and their doctor results"
      head={
        <>
          <Th>Model</Th>
          <Th>Tier</Th>
          <Th>Doctor</Th>
          <Th>Used by</Th>
          {manage && <Th right>Actions</Th>}
        </>
      }
    >
      {report.models.map((m) => (
        <Fragment key={m.name}>
          <tr className="border-t border-border align-top">
            <td className="px-3 py-2">
              <div className="font-mono text-xs font-medium">{m.name}</div>
              <div className="mt-0.5 flex flex-wrap items-center gap-1 text-xs text-muted">
                {m.provider ?? m.endpoint}
                {m.model_class && <span>· {m.model_class}</span>}
                {m.local ? <Badge tone="ok">local</Badge> : <Badge>hosted</Badge>}
              </div>
            </td>
            <td className="px-3 py-2">
              <TierCell m={m} />
            </td>
            <td className="max-w-80 px-3 py-2">
              <DoctorSummary d={m.doctor} />
            </td>
            <td className="px-3 py-2">
              {m.used_by.length === 0 ? (
                <span className="text-xs text-muted">no route</span>
              ) : (
                <span className="flex max-w-56 flex-wrap gap-1" title={m.used_by.join(", ")}>
                  {m.used_by.slice(0, 4).map((u) => (
                    <span key={u} className="chip">{u}</span>
                  ))}
                  {m.used_by.length > 4 && <span className="text-xs text-muted">+{m.used_by.length - 4} more</span>}
                </span>
              )}
            </td>
            {manage && (
              <td className="px-3 py-2 text-right">
                <button
                  type="button"
                  className="btn whitespace-nowrap"
                  onClick={() => setOpen(open === m.name ? null : m.name)}
                  disabled={!!disabled && open !== m.name}
                  title={disabled ?? undefined}
                  aria-expanded={open === m.name}
                  aria-controls={`doctor-${m.name}`}
                >
                  Run doctor
                </button>
              </td>
            )}
          </tr>
          {manage && open === m.name && (
            <tr className="border-t border-dashed border-border">
              <td colSpan={5} className="bg-surface/60 px-3 py-3" id={`doctor-${m.name}`}>
                <DoctorPanel model={m} onClose={() => setOpen(null)} />
              </td>
            </tr>
          )}
        </Fragment>
      ))}
    </DataTable>
  );
}

function useElapsed(active: boolean) {
  const [s, setS] = useState(0);
  useEffect(() => {
    if (!active) return;
    const start = Date.now();
    const t = setInterval(() => setS(Math.round((Date.now() - start) / 1000)), 1000);
    return () => {
      clearInterval(t);
      setS(0);
    };
  }, [active]);
  return s;
}

export function DoctorPanel({ model, onClose }: { model: ModelInfo; onClose: () => void }) {
  const qc = useQueryClient();
  const run = useMutation({
    mutationFn: () => api.runDoctor(model.name),
    onSettled: () => qc.invalidateQueries({ queryKey: ["admin", "models"] }),
  });
  const elapsed = useElapsed(run.isPending);
  const err = run.error instanceof ApiError ? run.error : run.error ? new ApiError(0, "error", (run.error as Error).message) : null;
  return (
    <div className="space-y-3 text-sm" aria-live="polite">
      {run.isIdle && (
        <DoctorConfirm model={model} onRun={() => run.mutate()} onCancel={onClose} />
      )}
      {run.isPending && (
        <div role="status" className="space-y-2">
          <p>
            Checking <span className="font-mono text-xs">{model.name}</span>… {elapsed > 0 && <span className="text-muted">{elapsed} s</span>}
          </p>
          <div className="h-1.5 w-64 overflow-hidden rounded-full bg-surface ring-1 ring-border" aria-hidden>
            <div className="h-full w-1/3 animate-pulse rounded-full bg-accent" />
          </div>
          <p className="text-xs text-muted">This can take up to a minute. You can keep using the page.</p>
        </div>
      )}
      {err && (
        <div className="space-y-2">
          <p role="alert" data-code={err.code} className="rounded-md border border-bad/40 bg-bad/5 px-3 py-2 text-bad">
            {doctorErrorText(err)}
          </p>
          <div className="flex gap-2">
            <button type="button" className="btn" onClick={() => run.reset()}>
              Back
            </button>
            <button type="button" className="btn" onClick={onClose}>
              Close
            </button>
          </div>
        </div>
      )}
      {run.data && <DoctorOutcome run={run.data} onClose={onClose} />}
    </div>
  );
}

export function DoctorConfirm({ model, onRun, onCancel }: { model: ModelInfo; onRun: () => void; onCancel: () => void }) {
  return (
    <div role="group" aria-label={`Confirm doctor run on ${model.name}`} className="space-y-2">
      <p>
        Run the doctor on <span className="font-mono text-xs font-medium">{model.name}</span>? It makes a few short calls to the model&apos;s endpoint
        ({model.endpoint}) to test text, tool calls, parallel tools and structured output, then records the tier it measured.
      </p>
      {!model.local && <p className="text-xs text-warn">This is a hosted model: the provider bills these calls (a few thousand tokens).</p>}
      <div className="flex gap-2">
        <button type="button" className="btn btn-primary" onClick={onRun}>
          Run doctor
        </button>
        <button type="button" className="btn" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </div>
  );
}

function DoctorOutcome({ run, onClose }: { run: DoctorRun; onClose: () => void }) {
  const r = run.result;
  const weaker = r.declared_tier && r.tier && r.tier > r.declared_tier;
  return (
    <div role="status" className="space-y-2">
      <p className={weaker ? "text-warn" : "text-ok"}>
        Done{r.calls ? ` after ${r.calls} calls` : ""}: measured <span className="font-mono font-semibold">{r.tier ?? "?"}</span>
        {r.declared_tier && <> (declared {r.declared_tier})</>}.{run.saved ? " Saved; routing uses this result now." : " Not saved."}
      </p>
      <DoctorSummary d={r} />
      <button type="button" className="btn" onClick={onClose}>
        Close
      </button>
    </div>
  );
}
