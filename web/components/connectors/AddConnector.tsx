"use client";

import { useEffect, useRef, useState } from "react";
import { isMethodAvailable, OAUTH_RUNBOOK_URL, orderedMethods, unavailableText } from "@/lib/connect";
import type { ConnectorManifest, ManifestMethod } from "@/lib/types";
import { ExternalLink } from "./connect-ui";
import { MethodForm } from "./MethodForm";
import { OAuthForm } from "./OAuthForm";

export interface AddStart {
  kind?: string;
  method?: string;
  name?: string;
}

function SourceIcon({ kind }: { kind: string }) {
  if (kind === "gdrive")
    return (
      <svg aria-hidden width="28" height="28" viewBox="0 0 28 28">
        <path d="M10 4h8l8 14h-8z" fill="#FBBC04" />
        <path d="M10 4L2 18l4 7 8-14z" fill="#34A853" />
        <path d="M6 25h16l4-7H10z" fill="#4285F4" />
      </svg>
    );
  return (
    <svg aria-hidden width="28" height="28" viewBox="0 0 28 28" fill="none" stroke="currentColor" strokeWidth="1.6" className="text-muted">
      <path d="M3 8a2 2 0 0 1 2-2h6l2 3h10a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
    </svg>
  );
}

/** Add connector: (1) pick a source, (2) pick a way to connect, (3) the method's form. */
export function AddConnector({
  manifests,
  defaultRoot,
  start,
  onDone,
  onCancel,
}: {
  manifests: ConnectorManifest[];
  defaultRoot?: string | null;
  start?: AddStart;
  onDone: (connectorId: string) => void;
  onCancel: () => void;
}) {
  const startKind = manifests.find((m) => m.kind === start?.kind);
  const [kind, setKind] = useState<string | null>(startKind?.kind ?? null);
  const [methodId, setMethodId] = useState<string | null>(startKind?.methods.find((m) => m.id === start?.method && isMethodAvailable(m))?.id ?? null);
  const manifest = manifests.find((m) => m.kind === kind) ?? null;
  const methods = manifest ? orderedMethods(manifest) : [];
  const usable = methods.filter(isMethodAvailable);
  // One usable way to connect: skip the choice.
  const method: ManifestMethod | null = manifest ? (methods.find((m) => m.id === methodId) ?? (methods.length === 1 && usable.length === 1 ? usable[0] : null)) : null;
  const step = !manifest ? 1 : !method ? 2 : 3;
  const total = manifest && methods.length === 1 ? 2 : 3;
  const shown = step === 3 && total === 2 ? 2 : step;

  const heading = useRef<HTMLHeadingElement>(null);
  const first = useRef(true);
  useEffect(() => {
    // Move focus to the new step's heading, except on first render (the Add button keeps the user's place).
    if (first.current) {
      first.current = false;
      if (!start?.kind) return;
    }
    heading.current?.focus();
  }, [step, start?.kind]);

  const title =
    step === 1 ? "Choose a source" : step === 2 ? `How do you want to connect ${manifest!.title}?` : `${manifest!.title}: ${method!.label}`;

  return (
    <section aria-labelledby="add-connector-title" className="card space-y-4 p-5">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <p className="text-xs font-medium uppercase tracking-wide text-muted">
          Add connector · Step {shown} of {total}
        </p>
        <button type="button" className="ml-auto text-xs text-muted underline underline-offset-2 hover:text-fg" onClick={onCancel}>
          Cancel
        </button>
      </div>
      <h2 id="add-connector-title" ref={heading} tabIndex={-1} className="text-base font-semibold tracking-tight outline-none">
        {title}
      </h2>

      {step === 1 && (
        <ul className="grid gap-3 sm:grid-cols-2" aria-label="Sources">
          {manifests.map((m) => (
            <li key={m.kind}>
              <button
                type="button"
                className="card flex h-full w-full items-start gap-3 p-4 text-left transition-colors hover:border-accent/60 hover:bg-surface"
                onClick={() => {
                  setKind(m.kind);
                  setMethodId(null);
                }}
              >
                <SourceIcon kind={m.kind} />
                <span className="min-w-0">
                  <span className="block font-medium">{m.title}</span>
                  <span className="block text-sm text-muted">{m.summary}</span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}

      {step === 2 && manifest && (
        <>
          <p className="text-sm text-muted">{manifest.summary} Pick one; you can switch later by adding another connector.</p>
          <ul className="grid gap-3 md:grid-cols-2" aria-label="Ways to connect">
            {methods.map((m) => {
              const ok = isMethodAvailable(m);
              const body = (
                <>
                  <span className="flex flex-wrap items-center gap-2">
                    <span className="font-medium">{m.label}</span>
                    {m.recommended && <span className="rounded bg-accent/10 px-1.5 py-px text-[11px] font-medium text-accent">Recommended</span>}
                  </span>
                  <span className="mt-1 block text-sm text-muted">{m.description}</span>
                  {m.coverage && (
                    <span className="mt-2 block text-xs">
                      <span className="text-muted">Indexes: </span>
                      {m.coverage}
                    </span>
                  )}
                </>
              );
              return (
                <li key={m.id}>
                  {ok ? (
                    <button
                      type="button"
                      className={`card flex h-full w-full flex-col items-start justify-start p-4 text-left transition-colors hover:border-accent/60 hover:bg-surface ${m.recommended ? "border-accent/40" : ""}`}
                      onClick={() => setMethodId(m.id)}
                    >
                      {body}
                    </button>
                  ) : (
                    <div className="card h-full p-4 opacity-80" aria-disabled="true">
                      <div className="opacity-60">{body}</div>
                      <p className="mt-3 rounded-md border border-border bg-surface px-2.5 py-1.5 text-xs">
                        {unavailableText(m)} <ExternalLink href={OAUTH_RUNBOOK_URL}>Setup guide for operators</ExternalLink>
                      </p>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
          <div className="flex border-t border-border pt-4">
            <button type="button" className="btn" onClick={() => setKind(null)}>
              Back
            </button>
          </div>
        </>
      )}

      {step === 3 && manifest && method && (
        <>
          <p className="text-sm text-muted">{method.description}</p>
          {method.id === "oauth" ? (
            <OAuthForm
              manifest={manifest}
              method={method}
              initialName={start?.name}
              onDone={onDone}
              onCancel={onCancel}
              onBack={() => (methods.length > 1 ? setMethodId(null) : setKind(null))}
            />
          ) : (
            <MethodForm
              manifest={manifest}
              method={method}
              defaultRoot={defaultRoot}
              onDone={onDone}
              onCancel={onCancel}
              onBack={() => {
                if (methods.length > 1) setMethodId(null);
                else setKind(null);
              }}
            />
          )}
        </>
      )}
    </section>
  );
}
