"use client";

import { useState, type ReactNode } from "react";

export function CopyButton({ value, label = "Copy", ariaLabel }: { value: string; label?: string; ariaLabel?: string }) {
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle");
  return (
    <>
      <button
        type="button"
        className="btn"
        aria-label={ariaLabel && state !== "copied" ? ariaLabel : undefined}
        onClick={() => {
          navigator.clipboard.writeText(value).then(
            () => setState("copied"),
            () => setState("failed"),
          );
        }}
      >
        {state === "copied" ? "Copied" : label}
      </button>
      <span role="status" className="text-xs text-bad">
        {state === "failed" ? "Copy failed: select the text and copy it manually." : ""}
      </span>
    </>
  );
}

/** Shows a secret exactly once. The parent drops it from state when `onDone` fires. */
export function SecretOnce({
  title,
  secret,
  onDone,
  doneLabel = "I have saved it",
  children,
}: {
  title: string;
  secret: string;
  onDone: () => void;
  doneLabel?: string;
  children?: ReactNode;
}) {
  return (
    <div role="region" aria-label={title} className="space-y-3 rounded-md border border-warn/40 bg-warn/5 p-3">
      <p className="text-sm font-medium">{title}</p>
      <code data-testid="secret" className="block break-all rounded border border-border bg-surface px-2.5 py-2 font-mono text-xs">
        {secret}
      </code>
      <p className="text-xs text-warn">This will not be shown again. Copy it now and store it somewhere safe.</p>
      {children}
      <div className="flex items-center gap-2">
        <CopyButton value={secret} />
        <button type="button" className="btn btn-primary" onClick={onDone}>
          {doneLabel}
        </button>
      </div>
    </div>
  );
}

/** Renders children only for workspace admins; a missing role counts as member. */
export function AdminOnly({ role, children }: { role: string | undefined; children?: ReactNode }) {
  return role === "admin" ? <>{children}</> : null;
}
