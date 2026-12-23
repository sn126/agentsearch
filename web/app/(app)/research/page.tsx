"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { buildLookup, CitationList, CitedText } from "@/components/Citations";
import { StepTrace } from "@/components/StepTrace";
import { ConfidenceBadge, ErrorNote, FailureNote, PageTitle, RedactedNotice, RequireKey, StatusDot, TierSelect } from "@/components/ui";
import { api, normaliseRunError } from "@/lib/api";
import { disabledTiers, pickTier, useBudget } from "@/lib/budget";
import { flattenOutput, basisFor, RESEARCH_TEMPLATES, templateSchemaText, type ResearchTemplate } from "@/lib/research";
import type { Run, Tier } from "@/lib/types";
import { LOST_CONNECTION } from "@/lib/runErrors";
import { isRunDone, useRunStream } from "@/lib/useRunStream";

const jsonSchemaText = z.string().superRefine((s, ctx) => {
  let v: unknown;
  try {
    v = JSON.parse(s);
  } catch (e) {
    ctx.addIssue({ code: "custom", message: `Invalid JSON: ${(e as Error).message}` });
    return;
  }
  const o = v as Record<string, unknown>;
  if (!o || typeof o !== "object" || Array.isArray(o)) ctx.addIssue({ code: "custom", message: "Schema must be a JSON object" });
  else if (o.type !== "object") ctx.addIssue({ code: "custom", message: 'Top-level "type" must be "object"' });
  else if (!o.properties || typeof o.properties !== "object")
    ctx.addIssue({ code: "custom", message: 'Top-level schema needs a "properties" object' });
});

const schema = z.object({
  input: z.string().trim().min(1, "Describe the research task"),
  output_schema: jsonSchemaText,
});
type Form = z.infer<typeof schema>;

export default function ResearchPage() {
  return (
    <RequireKey feature="research">
      <Research />
    </RequireKey>
  );
}

function Research() {
  const [tier, setTier] = useState<Tier>("base");
  const [runId, setRunId] = useState<string | null>(null);
  const [tpl, setTpl] = useState<ResearchTemplate>(RESEARCH_TEMPLATES[0]);
  const [advanced, setAdvanced] = useState(false);
  const form = useForm<Form>({
    resolver: zodResolver(schema),
    mode: "onChange",
    defaultValues: { input: RESEARCH_TEMPLATES[0].example, output_schema: templateSchemaText(RESEARCH_TEMPLATES[0]) },
  });
  const pick = (t: ResearchTemplate) => {
    // replace the task text only while it is still the previous template's example
    if (form.getValues("input").trim() === tpl.example || !form.getValues("input").trim()) form.setValue("input", t.example, { shouldValidate: true });
    form.setValue("output_schema", templateSchemaText(t), { shouldValidate: true });
    setTpl(t);
    if (t.id === "custom") setAdvanced(true);
  };
  const budget = useBudget();
  const effTier = pickTier(tier, budget.data);
  const qc = useQueryClient();
  const start = useMutation({
    mutationFn: (v: Form) => api.research(v.input, JSON.parse(v.output_schema), effTier),
    onSuccess: (r) => setRunId(r.run_id),
    onError: () => qc.invalidateQueries({ queryKey: ["budget"] }),
  });
  const errs = form.formState.errors;

  return (
    <>
      <PageTitle sub="Pick what you want back; every field of the result carries citations and a confidence.">Research</PageTitle>
      <form onSubmit={form.handleSubmit((v) => start.mutate(v))} className="card mb-5 space-y-3 p-4" noValidate>
        <fieldset>
          <legend className="label">What do you want back?</legend>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
            {RESEARCH_TEMPLATES.map((t) => (
              <label
                key={t.id}
                className={`cursor-pointer rounded-md border px-3 py-2 text-sm ${tpl.id === t.id ? "border-accent bg-accent/5" : "border-border hover:border-muted"}`}
              >
                <input type="radio" name="research-template" className="sr-only" checked={tpl.id === t.id} onChange={() => pick(t)} />
                <span className="font-medium">{t.label}</span>
              </label>
            ))}
          </div>
          <p className="mt-1 text-xs text-muted">{tpl.blurb}</p>
        </fieldset>
        <div>
          <label htmlFor="input" className="label">
            Task
          </label>
          <textarea id="input" rows={3} className="input" aria-invalid={!!errs.input} {...form.register("input")} />
          {errs.input && <p role="alert" className="mt-1 text-xs text-bad">{errs.input.message}</p>}
        </div>
        <details open={advanced || !!errs.output_schema} onToggle={(e) => setAdvanced(e.currentTarget.open)}>
          <summary className="cursor-pointer text-sm text-muted">{tpl.id === "custom" ? "JSON Schema" : "Advanced: edit the JSON Schema"}</summary>
          <div className="mt-2 flex flex-col">
            <div className="flex items-baseline">
              <label htmlFor="schema" className="label">
                Output JSON Schema
              </label>
              <button
                type="button"
                className="ml-auto text-xs text-muted hover:text-fg"
                onClick={() => form.setValue("output_schema", templateSchemaText(tpl), { shouldValidate: true })}
              >
                Reset to template
              </button>
            </div>
            <textarea
              id="schema"
              rows={12}
              spellCheck={false}
              className="input font-mono text-xs"
              aria-invalid={!!errs.output_schema}
              aria-describedby="schema-status"
              {...form.register("output_schema")}
            />
            <p id="schema-status" role="status" className={`mt-1 text-xs ${errs.output_schema ? "text-bad" : "text-muted"}`}>
              {errs.output_schema?.message ?? "Valid JSON Schema object."}
            </p>
          </div>
        </details>
        <div className="flex items-center gap-3">
          <TierSelect value={effTier} onChange={setTier} name="research-tier" disabled={disabledTiers(budget.data)} />
          <button type="submit" className="btn btn-primary ml-auto" disabled={start.isPending}>
            {start.isPending ? "Starting…" : "Run research"}
          </button>
        </div>
      </form>
      <ErrorNote error={start.error} />
      {runId && <RunPanel key={runId} runId={runId} />}
    </>
  );
}

function RunPanel({ runId }: { runId: string }) {
  const [attempt, setAttempt] = useState(0);
  const view = useRunStream(runId, attempt);
  const done = isRunDone(view);
  const qc = useQueryClient();
  const run = useQuery({ queryKey: ["run", runId], queryFn: () => api.getRun(runId), enabled: done });
  const cancel = useMutation({ mutationFn: () => api.cancelRun(runId) });
  useEffect(() => {
    if (done) qc.invalidateQueries({ queryKey: ["budget"] });
  }, [done, qc]);

  return (
    <section aria-label="Research run" className="space-y-3">
      <div className="flex items-center gap-3 text-sm">
        <span className="font-mono text-xs text-muted">{runId}</span>
        <StatusDot state={run.data?.status ?? view.state} />
        {view.connection === "reconnecting" && <span className="text-xs text-warn">reconnecting…</span>}
        <span className="text-xs text-muted" aria-live="polite">
          {view.progress.step !== undefined && `step ${view.progress.step} · `}
          {view.progress.sources_considered !== undefined &&
            `${view.progress.sources_considered} sources considered, ${view.progress.sources_read ?? 0} read`}
        </span>
        {!done && (
          <button type="button" className="btn btn-danger ml-auto" onClick={() => cancel.mutate()} disabled={cancel.isPending}>
            Stop
          </button>
        )}
      </div>
      {view.lost && <FailureNote code={LOST_CONNECTION} message="" onRetry={() => setAttempt((a) => a + 1)} />}
      {view.error && !run.data && <FailureNote code={view.errorCode ?? "run_failed"} message={view.error} />}
      <StepTrace events={view.events} progress={view.progress} />
      <ErrorNote error={run.error} />
      {run.data && <OutputTable run={run.data} streamedSources={view.sources} />}
    </section>
  );
}

function OutputTable({ run, streamedSources }: { run: Run; streamedSources: Parameters<typeof buildLookup>[0] }) {
  if (run.status === "failed") {
    const e = normaliseRunError(run.error) ?? { code: "run_failed", message: "" };
    return <FailureNote code={e.code} message={e.message} />;
  }
  if (!run.output) return <p className="text-sm text-muted">No output{run.status === "cancelled" ? " (cancelled)" : ""}.</p>;
  const lookup = buildLookup(run.sources?.length ? run.sources : streamedSources, run.basis);
  const rows = flattenOutput(run.output);
  return (
    <div className="card overflow-x-auto">
      <table className="w-full text-sm">
        <caption className="sr-only">Research output fields</caption>
        <thead className="border-b border-border text-left text-xs text-muted">
          <tr>
            <th scope="col" className="px-3 py-2 font-medium">Field</th>
            <th scope="col" className="px-3 py-2 font-medium">Value</th>
            <th scope="col" className="px-3 py-2 font-medium">Confidence</th>
            <th scope="col" className="px-3 py-2 font-medium">Citations</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => {
            const b = basisFor(run.basis, r.path);
            return (
              <tr key={r.path} className="border-b border-border align-top last:border-0">
                <th scope="row" className="whitespace-nowrap px-3 py-2 text-left font-mono text-xs font-normal">
                  {r.path}
                </th>
                <td className="px-3 py-2">
                  {r.redacted ? <RedactedNotice compact /> : typeof r.value === "string" ? <CitedText text={r.value} lookup={lookup} /> : <span>{formatValue(r.value)}</span>}
                  {b?.reasoning && !r.redacted && <p className="mt-1 text-xs text-muted">{b.reasoning}</p>}
                </td>
                <td className="px-3 py-2">{b ? <ConfidenceBadge value={b.confidence} /> : <span className="text-xs text-muted">—</span>}</td>
                <td className="min-w-48 px-3 py-2">{b ? <CitationList citations={b.citations} lookup={lookup} /> : <span className="text-xs text-muted">—</span>}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

const formatValue = (v: unknown) => (v === null || v === undefined ? "—" : typeof v === "object" ? JSON.stringify(v) : String(v));
