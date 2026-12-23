"use client";

import { useEffect } from "react";
import { refreshSession } from "./api";
import { getSession } from "./auth";
import { migrateLegacyKey } from "./legacyKey";

let boot: Promise<void> | null = null;

/** Once per page load: migrate a legacy stored key (if any), then ask the API whether this browser is signed in. */
export function bootSession(): Promise<void> {
  boot ??= (async () => {
    const legacy = await migrateLegacyKey();
    if (legacy === "migrated" && getSession().status === "signed_in") return;
    await refreshSession();
  })();
  return boot;
}

/** Tests only. */
export function resetBootForTests(): void {
  boot = null;
}

/** Mount once (Providers): starts the session check in the browser. */
export function useSessionBoot(): void {
  useEffect(() => {
    void bootSession();
  }, []);
}
