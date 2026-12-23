import Link from "next/link";
import { PageTitle } from "@/components/ui";
import type { CallbackAction } from "@/lib/sso";

/** The error / empty states of /auth/callback. */
export function CallbackResult({ action }: { action: Exclude<CallbackAction, { kind: "token" }> }) {
  return (
    <div className="mx-auto max-w-lg">
      <PageTitle>{action.kind === "error" ? "Sign-in failed" : "Nothing to sign in with"}</PageTitle>
      <div className="card space-y-3 p-4">
        {action.kind === "error" ? (
          <div role="alert" data-testid="callback-error" className="space-y-1 text-sm">
            <p>{action.text}</p>
            {action.detail && action.detail !== action.text && <p className="text-xs text-muted">Details: {action.detail}</p>}
            <p className="font-mono text-xs text-muted">{action.code}</p>
          </div>
        ) : (
          <p data-testid="callback-empty" className="text-sm">
            This page expects a sign-in result from your identity provider, but none was found. Start the sign-in again.
          </p>
        )}
        <Link href="/signin" className="btn btn-primary inline-flex" id="callback-back">
          Back to sign in
        </Link>
      </div>
    </div>
  );
}
