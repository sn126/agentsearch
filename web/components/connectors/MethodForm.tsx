"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useId, useMemo, useRef, useState } from "react";
import { ErrorNote } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import {
  buildConfig,
  checklistState,
  fieldError,
  handoffValues,
  isSecretField,
  makeLookup,
  projectIdOf,
} from "@/lib/connect";
import { SCHEDULES, scheduleValue } from "@/lib/connectors";
import type { Connector, ConnectorManifest, Diagnostic, ManifestMethod } from "@/lib/types";
import { DiagnosticsList, HowToGet, StepList } from "./connect-ui";
import { FileField, type FileFieldState } from "./FileField";
import { HandoffPanel } from "./HandoffPanel";

/** Name and schedule, shared by every method. */
export function NameSchedule({
  name,
  schedule,
  onName,
  onSchedule,
  nameError,
  existingCron,
  namePlaceholder,
}: {
  name: string;
  schedule: string;
  onName: (v: string) => void;
  onSchedule: (v: string) => void;
  nameError?: string | null;
  existingCron?: string | null;
  namePlaceholder?: string;
}) {
  const id = useId();
  const known = SCHEDULES.some((s) => s.value === scheduleValue(existingCron));
  return (
    <div className="grid gap-3 md:grid-cols-2">
      <div>
        <label htmlFor={`${id}-name`} className="label">
          Name
        </label>
        <input
          id={`${id}-name`}
          className="input"
          value={name}
          placeholder={namePlaceholder}
          aria-invalid={!!nameError}
          aria-describedby={nameError ? `${id}-name-err` : `${id}-name-help`}
          onChange={(e) => onName(e.target.value)}
        />
        {nameError ? (
          <p id={`${id}-name-err`} role="alert" className="mt-1 text-xs text-bad">
            {nameError}
          </p>
        ) : (
          <p id={`${id}-name-help`} className="mt-1 text-xs text-muted">
            Shown to people next to search results, e.g. “Finance drive”.
          </p>
        )}
      </div>
      <div>
        <label htmlFor={`${id}-sched`} className="label">
          Sync
        </label>
        <select id={`${id}-sched`} className="input" value={schedule} onChange={(e) => onSchedule(e.target.value)}>
          {existingCron != null && !known && <option value={scheduleValue(existingCron)}>{existingCron}</option>}
          {SCHEDULES.map((s) => (
            <option key={s.label} value={s.value}>
              {s.label}
            </option>
          ))}
        </select>
        <p className="mt-1 text-xs text-muted">How often new and changed documents are picked up.</p>
      </div>
    </div>
  );
}

/** Diagnostics from a 400 invalid_config on create/save, when the backend attached them. */
const diagnosticsOf = (e: unknown): Diagnostic[] | null => {
  if (!(e instanceof ApiError) || e.code !== "invalid_config") return null;
  const d = e.details?.diagnostics;
  return Array.isArray(d) ? (d as Diagnostic[]) : null;
};

/**
 * A method that is filled in here (service account key, server folder, …): fields rendered from the manifest,
 * derived next steps, Test connection, Ask your admin, then Create. With `existing`, edits that connector.
 */
export function MethodForm({
  manifest,
  method,
  existing,
  defaultRoot,
  onDone,
  onCancel,
  onBack,
}: {
  manifest: ConnectorManifest;
  method: ManifestMethod;
  existing?: Connector;
  defaultRoot?: string | null;
  onDone: (connectorId: string) => void;
  onCancel: () => void;
  onBack?: () => void;
}) {
  const qc = useQueryClient();
  const id = useId();
  const fields = useMemo(() => method.fields ?? [], [method.fields]);
  const cfg = (existing?.config ?? {}) as Record<string, unknown>;
  const [name, setName] = useState(existing?.name ?? "");
  const [schedule, setSchedule] = useState(existing ? scheduleValue(existing.schedule_cron) : SCHEDULES[0].value);
  const [text, setText] = useState<Record<string, string>>(() =>
    Object.fromEntries(fields.filter((f) => !isSecretField(f)).map((f) => [f.key, typeof cfg[f.key] === "string" ? (cfg[f.key] as string) : ""])),
  );
  const [files, setFiles] = useState<Record<string, FileFieldState>>({});
  const [touched, setTouched] = useState(false);
  const [diag, setDiag] = useState<{ sig: string; list: Diagnostic[] } | null>(null);
  const resultsRef = useRef<HTMLDivElement>(null);

  const secretFields = fields.filter(isSecretField);
  const parsed: Record<string, unknown> = { ...text };
  for (const f of secretFields) if (files[f.key]?.value !== undefined) parsed[f.key] = files[f.key].value;
  const newSecrets = secretFields.some((f) => files[f.key]?.value !== undefined);
  const lookup = makeLookup(parsed, method.scopes);
  const projectId = projectIdOf(parsed);

  // Editing a key-based connector: the saved key never comes back, so the config is only sent with a new key.
  const sendConfig = !existing || secretFields.length === 0 || newSecrets;
  const textChanged = !!existing && fields.some((f) => !isSecretField(f) && (text[f.key] ?? "") !== String(cfg[f.key] ?? ""));
  const config = buildConfig(fields, parsed);
  const sig = JSON.stringify(config);

  const errors: Record<string, string | null> = {};
  for (const f of fields) {
    if (isSecretField(f)) {
      if (files[f.key]?.error) errors[f.key] = files[f.key].error!;
      else if (f.required && !existing && files[f.key]?.value === undefined) errors[f.key] = `Add the ${f.label.toLowerCase()}`;
    } else errors[f.key] = fieldError(f, text[f.key] ?? "");
  }
  const nameError = name.trim() ? null : "Give the connector a name";
  const complete = !nameError && Object.values(errors).every((e) => !e);
  const allSecretsParsed = secretFields.length > 0 && secretFields.every((f) => files[f.key]?.value !== undefined);
  const showNext = !!method.next_steps?.length && (secretFields.length === 0 || allSecretsParsed);

  const test = useMutation({
    mutationFn: () =>
      existing && !newSecrets && !textChanged ? api.diagnoseConnector(existing.id) : api.diagnoseDraft({ kind: manifest.kind, method: method.id, config }),
    onSuccess: (r) => {
      setDiag({ sig, list: r.diagnostics });
      requestAnimationFrame(() => resultsRef.current?.scrollIntoView({ block: "nearest" }));
    },
  });
  const stale = !!diag && diag.sig !== sig;
  const needsChecks = manifest.checks.length > 0 && sendConfig;
  const passed = !!diag && !stale && checklistState(diag.list) === "ok";

  const save = useMutation({
    mutationFn: async () => {
      if (existing)
        return api.patchConnector(existing.id, { name: name.trim(), schedule_cron: schedule, ...(sendConfig ? { config } : {}) });
      return api.createConnector({ kind: manifest.kind, name: name.trim(), config, schedule_cron: schedule });
    },
    onSuccess: async (c) => {
      await qc.invalidateQueries({ queryKey: ["connectors"] });
      await qc.invalidateQueries({ queryKey: ["onboarding"] });
      onDone(c?.id ?? existing?.id ?? "");
    },
    onError: (e) => {
      const d = diagnosticsOf(e);
      if (d) setDiag({ sig, list: d });
    },
  });

  const blockedByKey = !!existing && secretFields.length > 0 && textChanged && !newSecrets;
  const canTest = complete && !blockedByKey && (sendConfig || !!existing);
  const canSave = complete && !blockedByKey && (!needsChecks || passed);
  const saveHint = !complete
    ? "Fill in the fields above first."
    : blockedByKey
      ? "To change these settings, choose the key file again (the saved key is never sent back to your browser)."
      : needsChecks && !passed
        ? diag && !stale && checklistState(diag.list) === "pending"
          ? "Create unlocks once Google finishes authorizing the key."
          : "Test the connection first; Create unlocks when the checks pass."
        : null;

  return (
    <form
      noValidate
      aria-label={existing ? `Edit ${existing.name}` : `Connect ${manifest.title} with a ${method.label.toLowerCase()}`}
      className="space-y-5"
      onSubmit={(e) => {
        e.preventDefault();
        setTouched(true);
        if (canSave) save.mutate();
      }}
    >
      <NameSchedule
        name={name}
        schedule={schedule}
        onName={setName}
        onSchedule={setSchedule}
        nameError={touched ? nameError : null}
        existingCron={existing?.schedule_cron}
        namePlaceholder={manifest.title}
      />

      {fields.map((f) =>
        isSecretField(f) ? (
          <div key={f.key}>
            <FileField
              field={f}
              state={files[f.key] ?? {}}
              onChange={(s) => setFiles((x) => ({ ...x, [f.key]: s }))}
              keepNote={existing ? "A key is saved. Choose a new file only to replace it." : undefined}
            />
            {touched && !files[f.key]?.error && errors[f.key] && (
              <p role="alert" className="mt-1 text-xs text-bad">
                {errors[f.key]}
              </p>
            )}
            <HowToGet field={f} lookup={lookup} />
          </div>
        ) : (
          <div key={f.key}>
            <label htmlFor={`${id}-${f.key}`} className="label">
              {f.label}
              {!f.required && !/optional/i.test(f.label) && " (optional)"}
            </label>
            <input
              id={`${id}-${f.key}`}
              type={f.type === "email" ? "email" : "text"}
              className={`input ${f.key === "root" || f.key.endsWith("_id") ? "font-mono text-xs" : ""}`}
              placeholder={f.key === "root" && defaultRoot ? defaultRoot : f.placeholder}
              value={text[f.key] ?? ""}
              aria-invalid={touched && !!errors[f.key]}
              aria-describedby={`${id}-${f.key}-help`}
              onChange={(e) => setText((x) => ({ ...x, [f.key]: e.target.value }))}
            />
            {touched && errors[f.key] && (
              <p role="alert" className="mt-1 text-xs text-bad">
                {errors[f.key]}
              </p>
            )}
            <p id={`${id}-${f.key}-help`} className="mt-1 text-xs text-muted">
              {f.help}
              {f.key === "root" && defaultRoot && (
                <>
                  {" "}
                  Your workspace folder is <code>{defaultRoot}</code>.
                </>
              )}
            </p>
            <HowToGet field={f} lookup={lookup} />
          </div>
        ),
      )}

      {showNext && (
        <section aria-labelledby={`${id}-next`} className="space-y-3 rounded-lg border border-accent/30 bg-accent/5 p-4">
          <div>
            <h3 id={`${id}-next`} className="font-semibold">
              Next steps{projectId ? <> for project <code className="font-mono text-[13px]">{projectId}</code></> : null}
            </h3>
            <p className="text-xs text-muted">Links open your own project in a new tab. Do these, then test the connection below.</p>
          </div>
          <StepList steps={method.next_steps!} lookup={lookup} label="Next steps" />
          {method.handoff && allSecretsParsed && (
            <HandoffPanel
              kind={manifest.kind}
              method={method}
              values={handoffValues(method, lookup)}
              connectorId={existing?.id}
              onTest={() => test.mutate()}
              testing={test.isPending}
            />
          )}
        </section>
      )}

      {(manifest.checks.length > 0 || diag) && (
        <section aria-labelledby={`${id}-test`} className="space-y-3">
          <div className="flex flex-wrap items-center gap-3">
            <h3 id={`${id}-test`} className="font-semibold">
              Check that it works
            </h3>
            <button
              type="button"
              className={`btn ${passed ? "" : "btn-primary"}`}
              disabled={blockedByKey || test.isPending}
              onClick={() => {
                setTouched(true);
                if (canTest) test.mutate();
              }}
            >
              {test.isPending ? "Testing…" : diag ? "Test again" : "Test connection"}
            </button>
            {!diag && !test.isPending && <span className="text-xs text-muted">Checks the settings with {manifest.title} without saving anything.</span>}
            {test.isPending && (
              <span role="status" className="text-xs text-muted">
                Checking with {manifest.title}…
              </span>
            )}
          </div>
          <div ref={resultsRef}>{diag && <DiagnosticsList diagnostics={diag.list} stale={stale} />}</div>
          <ErrorNote error={test.error} />
        </section>
      )}

      <div className="flex flex-wrap items-center gap-2 border-t border-border pt-4">
        {onBack && (
          <button type="button" className="btn" onClick={onBack}>
            Back
          </button>
        )}
        {saveHint && <p className="text-xs text-muted">{saveHint}</p>}
        <button type="button" className="btn ml-auto" onClick={onCancel}>
          Cancel
        </button>
        <button type="submit" className="btn btn-primary" disabled={!canSave || save.isPending}>
          {save.isPending ? "Saving…" : existing ? "Save changes" : "Create connector"}
        </button>
      </div>
      {save.error && !diagnosticsOf(save.error) && <ErrorNote error={save.error} />}
    </form>
  );
}
