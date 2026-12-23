// Pure helpers for the Connectors page (contract item 5).

import type { Connector, ConnectorRun } from "./types";

export const SCHEDULES = [
  { value: "*/15 * * * *", label: "Every 15 minutes" },
  { value: "0 * * * *", label: "Hourly" },
  { value: "0 3 * * *", label: "Daily" },
  { value: "", label: "Manual only" },
] as const;

/** Cron to short human text ("every 15 min"). Unknown expressions are shown verbatim. */
export function humanCron(cron: string | null | undefined): string {
  const c = (cron ?? "").trim();
  if (!c) return "manual only";
  let m = c.match(/^\*\/(\d+) \* \* \* \*$/);
  if (m) return m[1] === "1" ? "every minute" : `every ${m[1]} min`;
  if (/^0 \* \* \* \*$/.test(c)) return "hourly";
  m = c.match(/^(\d+) (\d+) \* \* \*$/);
  if (m) return `daily at ${m[2].padStart(2, "0")}:${m[1].padStart(2, "0")} UTC`;
  return c;
}

/** Pick the select value for a connector's cron (falls back to keeping the custom value). */
export const scheduleValue = (cron: string | null | undefined) => (cron ?? "").trim();

export function relativeTime(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "never";
  const diff = (Date.parse(iso) - now) / 1000;
  const abs = Math.abs(diff);
  const unit = abs < 60 ? [Math.round(abs), "s"] : abs < 3600 ? [Math.round(abs / 60), "min"] : abs < 86400 ? [Math.round(abs / 3600), "h"] : [Math.round(abs / 86400), "d"];
  if (abs < 5) return "just now";
  return diff < 0 ? `${unit[0]}${unit[1]} ago` : `in ${unit[0]}${unit[1]}`;
}

export const isPaused = (c: Pick<Connector, "paused" | "status">) => c.paused === true || c.status === "paused";
export const isRunning = (r: Pick<ConnectorRun, "status"> | null | undefined) => r?.status === "running" || r?.status === "queued";

/** Plain-language reason a file was not indexed. Unknown codes are shown as is. */
export function skipReasonText(code: string): string {
  switch (code) {
    case "no_text":
      return "PDF has no text layer";
    case "too_large":
      return "Too large";
    case "export_refused":
      return "Google won't export this file";
    case "unsupported":
      return "File type not supported yet";
    case "unreadable":
      return "File is damaged or password-protected";
    default:
      return code;
  }
}

/** Extra hint shown under a reason, when there is one worth saying. */
export function skipReasonHint(code: string): string | null {
  return code === "no_text" ? "Scanned documents need OCR, which is not supported yet." : null;
}

/** "1 document" / "1,234 documents". */
export function documentsText(n: number): string {
  return `${n.toLocaleString("en-US")} ${n === 1 ? "document" : "documents"}`;
}

/** One-line result of a sync run: counts, or the error. */
export function runSummary(r: ConnectorRun): string {
  const parts = [`${r.docs_upserted} upserted`, `${r.docs_deleted} deleted`];
  if (r.docs_skipped) parts.push(`${r.docs_skipped} not indexed`);
  if (r.errors) parts.push(`${r.errors} error${r.errors === 1 ? "" : "s"}`);
  return parts.join(", ");
}

/**
 * After "Sync now": the run we are waiting for is the newest one that is not `previousId`.
 * Returns it once it exists (finished or not), or null while the list has not changed yet.
 */
export function syncRunSince(runs: ConnectorRun[], previousId: string | null): ConnectorRun | null {
  const newest = runs[0];
  if (!newest || newest.id === previousId) return null;
  return newest;
}

/** The source a sync error is about, for plain sentences ("Google Drive refused a request"). */
function sourceNoun(raw: string, kind?: string | null): string {
  const k = `${kind ?? ""} ${raw}`.toLowerCase();
  if (/gdrive|google drive|googleapis/.test(k)) return "Google Drive";
  if (/\bfiles\b|folder/.test(kind ?? "")) return "the folder";
  return "the source";
}

/**
 * A sync run's raw error (Temporal / connector / HTTP text) as one plain sentence. The raw text stays available
 * behind "Technical details"; this never repeats it.
 */
export function syncErrorText(raw: string, kind?: string | null): string {
  const s = raw.toLowerCase();
  const src = sourceNoun(raw, kind);
  const Src = src.charAt(0).toUpperCase() + src.slice(1);
  if (s === "root_not_allowed" || s.includes("root_not_allowed"))
    return "This connector's folder is not under an approved root. Use your workspace folder or ask the operator to approve it.";
  if (/heartbeat timeout|start.to.close|schedule.to.close|activity (task )?(timed out|timeout)|worker (shut|restart)|cancel(l)?ed|terminated/.test(s))
    return "The sync was interrupted (the service restarted). It will retry on the next scheduled sync.";
  if (/invalid_grant|unauthori[sz]ed|\b401\b|token (has been )?(expired|revoked)|reauth/.test(s))
    return `${Src} no longer accepts this connection. Reconnect it from the connector's menu.`;
  if (/\b429\b|rate.?limit|quota|too many requests|userratelimitexceeded/.test(s))
    return `${Src} asked us to slow down (rate limit). The next sync will pick up where this one stopped.`;
  if (/\b403\b|forbidden|permission|insufficient|client error|\b4\d\d\b/.test(s))
    return `${Src} refused a request, usually for a file the connection is not allowed to read or export. Other files were still synced.`;
  if (/connecterror|connect(ion)? (error|refused|reset)|timed? ?out|name or service not known|temporary failure in name resolution|server error|\b5\d\d\b|network|unreachable/.test(s))
    return `Couldn't reach ${src}. The next scheduled sync will try again.`;
  if (/not found|no such file|does not exist|\b404\b/.test(s)) return `${Src} could not find the folder or file this connector points at.`;
  if (/exited \d+|traceback|exception|error/.test(s)) return "The connector stopped with an error. The next scheduled sync will try again.";
  return "The sync did not finish. The next scheduled sync will try again.";
}
