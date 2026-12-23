"use client";

import { useParams } from "next/navigation";
import { Suspense } from "react";
import { HandoffView } from "@/components/connectors/HandoffView";

/** Public "ask your admin" page: no sign-in, the token in the URL is the capability. */
export default function HandoffPage() {
  return (
    <Suspense fallback={<p className="text-sm text-muted">Loading…</p>}>
      <HandoffFromUrl />
    </Suspense>
  );
}

function HandoffFromUrl() {
  const params = useParams<{ token: string }>();
  return <HandoffView token={decodeURIComponent(String(params.token ?? ""))} />;
}
