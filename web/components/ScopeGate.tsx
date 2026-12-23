"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import type { ReactNode } from "react";
import { api } from "@/lib/api";
import { useSessionKey } from "@/lib/auth";
import { canUse, FEATURE_SCOPE, isService, type Feature } from "@/lib/scopes";
import type { Me } from "@/lib/types";

export function useMe() {
  const key = useSessionKey();
  return useQuery({ queryKey: ["me", key], queryFn: api.me, enabled: !!key });
}

/** Small notice shown to service accounts. */
export function ServiceNotice({ me, feature }: { me: Me; feature?: Feature }) {
  const needs = feature && feature !== "settings" ? FEATURE_SCOPE[feature] : null;
  return (
    <p role="note" className="rounded-md border border-border bg-surface px-3 py-2 text-sm text-muted">
      This is a service account ({me.email}). Scopes: <span className="font-mono text-xs">{(me.scopes ?? ["*"]).join(", ")}</span>.
      {needs && <> This page needs the <span className="font-mono text-xs">{needs}</span> scope, which this key does not have.</>}
      {feature === "settings" && <> Settings are for people; service accounts cannot manage keys or the workspace.</>}
    </p>
  );
}

/** Renders children only when the signed-in key may use `feature`; otherwise a short notice instead of the page. */
export function ScopeGate({ feature, me, children }: { feature: Feature; me: Me | undefined; children?: ReactNode }) {
  if (me && !canUse(me, feature) && me.role === "auditor")
    return (
      <p role="note" className="rounded-md border border-border bg-surface px-3 py-2 text-sm text-muted">
        Your role (auditor) gives access to the audit log and erasure receipts, not to documents. Open the{" "}
        <Link href="/admin/audit" className="text-accent underline">
          audit log
        </Link>
        .
      </p>
    );
  if (me && !canUse(me, feature)) return <ServiceNotice me={me} feature={feature} />;
  return <>{children}</>;
}

export { isService };
