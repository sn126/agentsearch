"use client";

import type { ReactNode } from "react";
import { useSessionKey } from "@/lib/auth";

/**
 * Client island for the static landing page: renders `signedIn` when this browser has a session (the API's
 * HttpOnly cookie, confirmed by GET /v1/auth/session), otherwise `children`. The server render (and first
 * paint) is `children`.
 */
export function SignedInSwap({ signedIn, children }: { signedIn: ReactNode; children: ReactNode }) {
  const key = useSessionKey();
  return <>{key ? signedIn : children}</>;
}
