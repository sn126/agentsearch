"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { ErrorNote, PageTitle } from "@/components/ui";
import { internalHref, nextStep, SETUP_STATUS } from "@/lib/admin";
import type { SetupReport, SetupStep } from "@/lib/admin-types";
import { api } from "@/lib/api";
import { Badge, Empty, Loading } from "./bits";

export function SetupScreen() {
  const q = useQuery({ queryKey: ["admin", "setup"], queryFn: api.setup });
  return (
    <>
      <PageTitle sub="Work through these steps to get the workspace ready for a pilot. Each step checks itself, so come back here after every fix.">
        Pilot setup
      </PageTitle>
      <ErrorNote error={q.error} />
      {q.isPending && <Loading />}
      {q.data && <SetupView report={q.data} />}
    </>
  );
}

export function SetupView({ report }: { report: SetupReport }) {
  const steps = report.steps ?? [];
  if (steps.length === 0)
    return <Empty>No setup steps came back from the server. Reload the page; if this stays empty, the API may be older than the web app.</Empty>;
  const total = report.total || steps.length;
  const done = report.done ?? steps.filter((s) => s.status !== "todo").length;
  const ratio = total ? done / total : 0;
  const next = nextStep(steps);
  return (
    <div className="space-y-5">
      <div className="card space-y-2 p-4">
        <div className="flex items-baseline justify-between gap-3">
          <p className="text-sm">
            <span className="text-lg font-semibold tabular-nums">{done}</span> <span className="text-muted">of {total} steps done</span>
          </p>
          {next ? (
            <p className="text-sm text-muted">
              Next: <a href={`#step-${next.id}`} className="text-accent underline">{next.title}</a>
            </p>
          ) : (
            <p className="text-sm text-ok">Every required step is done.</p>
          )}
        </div>
        <div
          role="progressbar"
          aria-label="Pilot setup progress"
          aria-valuemin={0}
          aria-valuemax={total}
          aria-valuenow={done}
          aria-valuetext={`${done} of ${total} steps done`}
          className="h-2 overflow-hidden rounded-full bg-surface ring-1 ring-border"
        >
          <div className="h-full bg-accent" style={{ width: `${ratio * 100}%` }} />
        </div>
      </div>
      <ol className="space-y-2" aria-label="Setup steps">
        {steps.map((s, i) => (
          <StepItem key={s.id} n={i + 1} step={s} isNext={next?.id === s.id} />
        ))}
      </ol>
    </div>
  );
}

function StepMarker({ n, status }: { n: number; status: SetupStep["status"] }) {
  const base = "flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-xs font-semibold";
  if (status === "done")
    return (
      <span aria-hidden className={`${base} bg-ok/15 text-ok`}>
        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
          <path d="M3.5 8.5l3 3 6-7" />
        </svg>
      </span>
    );
  if (status === "warn")
    return (
      <span aria-hidden className={`${base} bg-warn/15 text-warn`}>
        !
      </span>
    );
  return (
    <span aria-hidden className={`${base} border border-border bg-surface text-muted`}>
      {n}
    </span>
  );
}

export function StepItem({ n, step, isNext }: { n: number; step: SetupStep; isNext?: boolean }) {
  const st = SETUP_STATUS[step.status] ?? SETUP_STATUS.todo;
  const href = internalHref(step.href);
  return (
    <li id={`step-${step.id}`} data-status={step.status} className={`card flex items-start gap-3 p-3.5 ${isNext ? "border-accent/60 ring-1 ring-accent/30" : ""}`}>
      <StepMarker n={n} status={step.status} />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="font-medium">
            <span className="sr-only">Step {n}: </span>
            {step.title}
          </h3>
          <Badge tone={st.tone}>{st.label}</Badge>
          {step.optional && <Badge>optional</Badge>}
          {isNext && <Badge tone="accent">next</Badge>}
        </div>
        {step.detail && <p className="mt-0.5 text-sm text-muted">{step.detail}</p>}
      </div>
      {href && (
        <Link href={href} className={`btn shrink-0 ${step.status === "todo" && isNext ? "btn-primary" : ""}`} aria-label={`${st.action}: ${step.title}`}>
          {st.action}
        </Link>
      )}
    </li>
  );
}
