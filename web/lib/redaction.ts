import type { Redacted } from "./types";

export function isRedacted(v: unknown): v is Redacted {
  return !!v && typeof v === "object" && (v as { redacted?: unknown }).redacted === true;
}
