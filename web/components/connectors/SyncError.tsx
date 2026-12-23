import { syncErrorText } from "@/lib/connectors";

/** A sync error as a plain sentence, with the raw text behind a small "Technical details" disclosure. */
export function SyncError({ raw, kind, count }: { raw: string; kind?: string | null; count?: number }) {
  return (
    <div className="space-y-0.5">
      <p className="text-bad">
        {syncErrorText(raw, kind)}
        {count && count > 1 ? ` (${count} errors)` : ""}
      </p>
      <details className="text-muted">
        <summary className="cursor-pointer select-none text-[11px]">Technical details</summary>
        <code className="block whitespace-pre-wrap break-all text-[11px]">{raw}</code>
      </details>
    </div>
  );
}
