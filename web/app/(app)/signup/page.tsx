"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { PageTitle } from "@/components/ui";
import { SecretOnce } from "@/components/SecretOnce";
import { api, ApiError, signInWithKey } from "@/lib/api";
import { useHydrated } from "@/lib/auth";
import { mapSignupError, secretDismiss, secretReveal, signupSchema, type SecretOnce as SecretState, type SignupForm } from "@/lib/signup";

export default function SignupPage() {
  const hydrated = useHydrated();
  const router = useRouter();
  const qc = useQueryClient();
  const cfg = useQuery({ queryKey: ["signup-config"], queryFn: api.signupConfig, retry: false });
  const form = useForm<SignupForm>({
    resolver: zodResolver(signupSchema),
    defaultValues: { invite_code: "", workspace: "", email: "" },
  });
  const [formError, setFormError] = useState<string | null>(null);
  const [created, setCreated] = useState<SecretState & { workspace: string }>({ secret: null, workspace: "" });

  const signup = useMutation({
    mutationFn: (v: SignupForm) => api.signup(v),
    onSuccess: (r) => {
      setFormError(null);
      setCreated({ ...secretReveal(r.api_key), workspace: r.workspace });
    },
    onError: (e) => {
      const f = mapSignupError(e);
      if (f.field) {
        form.setError(f.field, { message: f.message });
        setFormError(null);
      } else setFormError(f.message);
    },
  });

  if (!hydrated) return null;
  const errs = form.formState.errors;
  const closed = (cfg.data && cfg.data.mode === "closed") || (cfg.error instanceof ApiError && cfg.error.status === 403);

  return (
    <div className="mx-auto max-w-lg">
      <PageTitle sub="You need an invite code from the operator of this deployment.">Create a workspace</PageTitle>

      {created.secret ? (
        <div className="card space-y-4 p-4">
          <p className="text-sm">
            Workspace <span className="font-mono">{created.workspace}</span> is ready. You are its admin.
          </p>
          <SecretOnce
            title="Your API key"
            secret={created.secret}
            doneLabel="I have saved it, continue"
            onDone={async () => {
              // Sign this browser in with the new key (session cookie); the key itself is not kept.
              const r = created.secret ? await signInWithKey(created.secret) : "invalid";
              qc.clear();
              setCreated({ ...secretDismiss(), workspace: "" });
              router.push(r === "ok" ? "/chat" : "/signin");
            }}
          />
        </div>
      ) : closed ? (
        <div className="card p-4 text-sm" role="status">
          Sign-up is closed on this deployment.{" "}
          <Link href="/signin" className="text-accent underline">
            Sign in with an existing key
          </Link>
          .
        </div>
      ) : (
        <form onSubmit={form.handleSubmit((v) => signup.mutate(v))} className="card space-y-3 p-4" noValidate>
          <div>
            <label htmlFor="invite" className="label">
              Invite code
            </label>
            <input
              id="invite"
              autoComplete="off"
              className="input font-mono"
              placeholder="inv_…"
              aria-invalid={!!errs.invite_code}
              aria-describedby="invite-err"
              {...form.register("invite_code")}
            />
            {errs.invite_code && (
              <p id="invite-err" role="alert" className="mt-1 text-xs text-bad">
                {errs.invite_code.message}
              </p>
            )}
          </div>
          <div>
            <label htmlFor="ws" className="label">
              Workspace name
            </label>
            <input
              id="ws"
              autoComplete="off"
              className="input font-mono"
              placeholder="acme-research"
              aria-invalid={!!errs.workspace}
              aria-describedby="ws-help ws-err"
              {...form.register("workspace")}
            />
            <p id="ws-help" className="mt-1 text-xs text-muted">
              3 to 40 characters: lower-case letters, digits and hyphens.
            </p>
            {errs.workspace && (
              <p id="ws-err" role="alert" className="mt-1 text-xs text-bad">
                {errs.workspace.message}
              </p>
            )}
          </div>
          <div>
            <label htmlFor="email" className="label">
              Your email
            </label>
            <input
              id="email"
              type="email"
              autoComplete="email"
              className="input"
              placeholder="you@company.com"
              aria-invalid={!!errs.email}
              aria-describedby="email-err"
              {...form.register("email")}
            />
            {errs.email && (
              <p id="email-err" role="alert" className="mt-1 text-xs text-bad">
                {errs.email.message}
              </p>
            )}
          </div>
          {formError && (
            <p role="alert" className="rounded-md border border-bad/40 bg-bad/5 px-3 py-2 text-sm text-bad">
              {formError}
            </p>
          )}
          <div className="flex items-center gap-3">
            <button type="submit" className="btn btn-primary" disabled={signup.isPending}>
              {signup.isPending ? "Creating…" : "Create workspace"}
            </button>
            <Link href="/signin" className="text-sm text-muted hover:text-fg">
              Already have a key? Sign in
            </Link>
          </div>
        </form>
      )}
    </div>
  );
}
