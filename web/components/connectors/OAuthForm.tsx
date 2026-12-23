"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { ErrorNote } from "@/components/ui";
import { api } from "@/lib/api";
import { OAUTH_ATTEMPT_KEY, type OAuthAttempt } from "@/lib/connect";
import { SCHEDULES, scheduleValue } from "@/lib/connectors";
import type { Connector, ConnectorManifest, ManifestMethod } from "@/lib/types";
import { NameSchedule } from "./MethodForm";

/** Start (or restart, for a reconnect) the provider sign-in: a full-page redirect, back to /connectors. */
export async function startOAuth(attempt: OAuthAttempt): Promise<void> {
  try {
    window.sessionStorage.setItem(OAUTH_ATTEMPT_KEY, JSON.stringify(attempt));
  } catch {
    /* private mode: Try again just reopens the form */
  }
  const { authorize_url } = await api.oauthStart({
    kind: attempt.kind,
    name: attempt.name,
    schedule_cron: attempt.schedule_cron,
    ...(attempt.connector_id ? { connector_id: attempt.connector_id } : {}),
  });
  window.location.assign(authorize_url);
  // Keep the button in its busy state while the browser leaves the page.
  await new Promise(() => {});
}

export const providerName = (m: ManifestMethod) => (m.provider === "google" || /google/i.test(m.label) ? "Google" : m.label.replace(/^Sign in with /i, ""));

/** The sign-in method: name and schedule, then Continue with Google. With `existing`, edits name and schedule. */
export function OAuthForm({
  manifest,
  method,
  existing,
  initialName,
  onDone,
  onCancel,
  onBack,
}: {
  manifest: ConnectorManifest;
  method: ManifestMethod;
  existing?: Connector;
  initialName?: string;
  onDone: (id: string) => void;
  onCancel: () => void;
  onBack?: () => void;
}) {
  const qc = useQueryClient();
  const [name, setName] = useState(existing?.name ?? initialName ?? "");
  const [schedule, setSchedule] = useState(existing ? scheduleValue(existing.schedule_cron) : SCHEDULES[0].value);
  const [touched, setTouched] = useState(false);
  const provider = providerName(method);
  const nameError = name.trim() ? null : "Give the connector a name";

  const go = useMutation({
    mutationFn: () => startOAuth({ kind: manifest.kind, name: name.trim(), schedule_cron: schedule, ...(existing ? { connector_id: existing.id } : {}) }),
  });
  const save = useMutation({
    mutationFn: () => api.patchConnector(existing!.id, { name: name.trim(), schedule_cron: schedule }),
    onSuccess: async () => {
      await qc.invalidateQueries({ queryKey: ["connectors"] });
      onDone(existing!.id);
    },
  });
  const account = typeof existing?.config.account_email === "string" ? existing.config.account_email : null;

  return (
    <form
      noValidate
      aria-label={existing ? `Edit ${existing.name}` : `Connect ${manifest.title} by signing in with ${provider}`}
      className="space-y-5"
      onSubmit={(e) => {
        e.preventDefault();
        setTouched(true);
        if (nameError) return;
        if (existing) save.mutate();
        else go.mutate();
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
      {existing ? (
        <div className="rounded-md border border-border bg-surface/60 p-3 text-sm">
          <p>
            Connected by signing in with {provider}
            {account ? (
              <>
                {" "}
                as <span className="font-medium">{account}</span>
              </>
            ) : null}
            .
          </p>
          <p className="mt-1 text-xs text-muted">To use a different {provider} account, or if access stopped working, sign in again.</p>
          <button type="button" className="btn mt-2" onClick={() => go.mutate()} disabled={go.isPending}>
            {go.isPending ? `Opening ${provider}…` : `Reconnect with ${provider}`}
          </button>
        </div>
      ) : (
        <div className="space-y-2 rounded-md border border-border bg-surface/60 p-3 text-sm">
          <p className="font-medium">What happens next</p>
          <ol className="list-decimal space-y-1 pl-5 text-muted">
            <li>{provider} opens in this tab and asks you to choose an account.</li>
            <li>
              Allow read-only access. {method.coverage ? <>This connector will index: {method.coverage.toLowerCase()}.</> : null}
            </li>
            <li>You come back here and the first sync starts on its own.</li>
          </ol>
          <p className="text-xs text-muted">People only see answers from documents they can open themselves; sharing permissions come from {provider}.</p>
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2 border-t border-border pt-4">
        {onBack && (
          <button type="button" className="btn" onClick={onBack}>
            Back
          </button>
        )}
        <button type="button" className="btn ml-auto" onClick={onCancel}>
          Cancel
        </button>
        <button type="submit" className="btn btn-primary" disabled={go.isPending || save.isPending}>
          {existing ? (save.isPending ? "Saving…" : "Save changes") : go.isPending ? `Opening ${provider}…` : `Continue with ${provider}`}
        </button>
      </div>
      <ErrorNote error={go.error ?? save.error} />
    </form>
  );
}
