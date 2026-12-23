// Admin console: role → permission → section table (mirrors backend authz.py) and the
// pure helpers the admin screens share. No React and no API calls here, so everything is unit-testable.

import type { AuditFilters, Me, Role } from "./types";
import type { ErasureRequest, OverReasonKind, SetupStatus } from "./admin-types";

// ---------- permissions ----------

export type Permission =
  | "models.read"
  | "models.manage"
  | "access.review"
  | "coverage.read"
  | "tenant.manage"
  | "audit.read"
  | "erasure.read"
  | "erasure.manage"
  | "users.manage"
  | "scim.manage"
  | "directory.read";

/** Which roles hold each permission. Members hold none of these. */
export const PERMISSIONS: Record<Permission, readonly Role[]> = {
  "models.read": ["admin", "security_admin"],
  "models.manage": ["admin"],
  "access.review": ["admin", "security_admin"],
  "coverage.read": ["admin", "security_admin"],
  "tenant.manage": ["admin"],
  "audit.read": ["admin", "security_admin", "auditor"],
  "erasure.read": ["admin", "security_admin", "auditor"],
  "erasure.manage": ["admin"],
  "users.manage": ["admin"],
  "scim.manage": ["admin", "security_admin"],
  "directory.read": ["admin", "security_admin"],
};

/** A missing role (older backend) counts as member. */
export const roleOf = (me: Pick<Me, "role"> | null | undefined): Role => me?.role ?? "member";

export const can = (role: Role | null | undefined, perm: Permission): boolean => !!role && PERMISSIONS[perm].includes(role);

export const ROLE_LABEL: Record<Role, string> = {
  admin: "admin",
  member: "member",
  security_admin: "security admin",
  auditor: "auditor",
};

/** One line per role, shown next to every role picker. */
export const ROLE_INFO: Record<Role, string> = {
  admin: "Runs the workspace: members, connectors, models, retention and erasure. Sees everything in the admin console.",
  member: "Searches and chats over what their own source permissions allow. No admin console.",
  security_admin: "Reviews access, oversharing, models, coverage and the audit log; manages SCIM tokens. Cannot change members or erase data.",
  auditor: "Reads the audit log and erasure receipts. Cannot change anything.",
};

/** Roles that hold `perm`, in plain words ("admin or security admin"). */
export function rolesWith(perm: Permission): string {
  const r = PERMISSIONS[perm].map((x) => ROLE_LABEL[x]);
  return r.length <= 1 ? (r[0] ?? "nobody") : `${r.slice(0, -1).join(", ")} or ${r[r.length - 1]}`;
}

// ---------- sections ----------

export type SectionId = "setup" | "models" | "permissions" | "coverage" | "access" | "oversharing" | "audit" | "erasure" | "members";

export interface AdminSection {
  id: SectionId;
  href: string;
  label: string;
  /** The section shows when the role holds any of these. */
  anyOf: readonly Permission[];
}

export const SECTIONS: readonly AdminSection[] = [
  { id: "setup", href: "/admin", label: "Setup", anyOf: ["tenant.manage"] },
  { id: "models", href: "/admin/models", label: "Models", anyOf: ["models.read"] },
  { id: "permissions", href: "/admin/permissions", label: "Connectors & permissions", anyOf: ["access.review"] },
  { id: "coverage", href: "/admin/coverage", label: "Coverage", anyOf: ["coverage.read"] },
  { id: "access", href: "/admin/access", label: "Access review", anyOf: ["access.review"] },
  { id: "oversharing", href: "/admin/oversharing", label: "Oversharing", anyOf: ["access.review"] },
  { id: "audit", href: "/admin/audit", label: "Audit log", anyOf: ["audit.read"] },
  { id: "erasure", href: "/admin/erasure", label: "Erasure & retention", anyOf: ["erasure.read"] },
  { id: "members", href: "/admin/members", label: "Members & roles", anyOf: ["users.manage", "scim.manage"] },
];

export const sectionById = (id: SectionId): AdminSection => SECTIONS.find((s) => s.id === id)!;

export const canSee = (role: Role | null | undefined, id: SectionId): boolean => sectionById(id).anyOf.some((p) => can(role, p));

export const sectionsFor = (role: Role | null | undefined): AdminSection[] => SECTIONS.filter((s) => canSee(role, s.id));

/** Where /admin sends a role that cannot see Setup; null when it sees no section. */
export const firstSection = (role: Role | null | undefined): AdminSection | null => sectionsFor(role)[0] ?? null;

/** The Admin item in the main nav: humans whose role sees at least one section (admin, security admin, auditor). */
export const showAdminNav = (me: Me | null | undefined): boolean => !!me && me.kind !== "service" && sectionsFor(roleOf(me)).length > 0;

/** The section a pathname belongs to (longest href match; "/admin" itself is Setup). */
export function sectionForPath(path: string): AdminSection | null {
  const p = path.replace(/\/+$/, "") || "/";
  return [...SECTIONS].sort((a, b) => b.href.length - a.href.length).find((s) => p === s.href || p.startsWith(`${s.href}/`)) ?? null;
}

/** Text of the notice for a direct visit to a section the role cannot see. */
export function deniedText(role: Role, id: SectionId): string {
  const s = sectionById(id);
  const who = s.anyOf.map(rolesWith).join(" or ");
  return `Your role (${ROLE_LABEL[role]}) cannot see ${s.label}. It is available to: ${who}.`;
}

// ---------- query strings ----------

/** `?a=1&b=x` from defined, non-empty values (numbers and booleans included). */
export function qs(o: Record<string, string | number | boolean | null | undefined>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(o)) if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  const s = q.toString();
  return s ? `?${s}` : "";
}

/** Deep link to the access review for a person and/or document (`?user=&doc=` prefills and runs). */
export const accessHref = (user?: string | null, doc?: string | null) => `/admin/access${qs({ user: user?.replace(/^user:/, ""), doc })}`;

// ---------- time ----------

export const fmtTime = (iso: string | null | undefined): string => (iso ? new Date(iso).toLocaleString() : "never");

/** "3 h", "2 d 4 h", "45 min" for a positive duration in ms. */
export function duration(ms: number): string {
  const min = Math.round(Math.abs(ms) / 60_000);
  if (min < 60) return `${Math.max(1, min)} min`;
  const h = Math.floor(min / 60);
  if (h < 48) return `${h} h${min % 60 && h < 6 ? ` ${min % 60} min` : ""}`;
  const d = Math.floor(h / 24);
  return `${d} d${h % 24 ? ` ${h % 24} h` : ""}`;
}

/** `<input type="datetime-local">` value (local time) → ISO, or undefined for "" / invalid. */
export function localToIso(v: string): string | undefined {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(v)) return undefined;
  const t = new Date(v).getTime();
  return Number.isNaN(t) ? undefined : new Date(t).toISOString();
}

// ---------- erasure SLA ----------

export type Tone = "ok" | "warn" | "bad" | "muted" | "accent";

/** The SLA cell of an erasure request: countdown, overdue, or how it finished. */
export function slaStatus(
  r: Pick<ErasureRequest, "state" | "due_at" | "completed_at" | "overdue"> & { receipt?: { within_sla: boolean | null } | null },
  now = Date.now(),
): { text: string; tone: Tone; overdue: boolean } {
  const due = r.due_at ? Date.parse(r.due_at) : NaN;
  if (r.state === "completed") {
    const within = r.receipt?.within_sla ?? (r.completed_at && !Number.isNaN(due) ? Date.parse(r.completed_at) <= due : null);
    if (within === false) return { text: "Completed after the deadline", tone: "warn", overdue: false };
    return { text: "Completed within the deadline", tone: "ok", overdue: false };
  }
  if (r.state === "cancelled") return { text: "Cancelled", tone: "muted", overdue: false };
  if (Number.isNaN(due)) return { text: r.overdue ? "Overdue" : "No deadline", tone: r.overdue ? "bad" : "muted", overdue: r.overdue };
  if (r.overdue || due < now) return { text: `Overdue by ${duration(now - due)}`, tone: "bad", overdue: true };
  const left = due - now;
  return { text: `Due in ${duration(left)}`, tone: left < 4 * 3600_000 ? "warn" : "muted", overdue: false };
}

export const ERASURE_REASON: Record<string, string> = {
  source_deleted: "Deleted at the source",
  admin_request: "Admin request",
  retention: "Retention policy",
  subject_request: "Data subject request",
};

/** A readable subject for an erasure request (document title, user email, else the key). */
export function erasureSubject(r: Pick<ErasureRequest, "kind" | "subject" | "subject_key">): string {
  const s = r.subject ?? {};
  const pick = (k: string) => (typeof s[k] === "string" && s[k] ? (s[k] as string) : null);
  return (r.kind === "user" ? (pick("email") ?? pick("display_name")) : (pick("title") ?? pick("source_id"))) ?? r.subject_key;
}

// ---------- retention ----------

export const RETENTION_KINDS = [
  { kind: "runs", label: "Runs and answers", help: "Questions, answers and research runs, with their sources." },
  { kind: "superseded_versions", label: "Old document versions", help: "Earlier versions of a document after it changes at the source." },
  { kind: "deleted_documents", label: "Documents deleted at the source", help: "How long the copy is kept after the source deletes it." },
  { kind: "unseen_documents", label: "Documents no sync has seen", help: "Documents that stopped appearing in syncs without a delete event." },
] as const;

/** "90 days", "1 hour", "keep forever". */
export function daysText(days: number | null | undefined): string {
  if (days === null || days === undefined) return "keep forever";
  if (days < 1) {
    const h = Math.round(days * 24);
    return h <= 0 ? "immediately" : `${h} hour${h === 1 ? "" : "s"}`;
  }
  return `${+days.toFixed(2)} day${days === 1 ? "" : "s"}`;
}

// ---------- oversharing / access ----------

export const REASON_LABEL: Record<OverReasonKind, string> = {
  public: "Public",
  domain: "Whole domain",
  everyone: "Everyone group",
  link: "Sharing link",
  large_group: "Large group",
  broad_reach: "Broad reach",
};

/** Plain-language tooltip for each overshare reason. `t` carries the report thresholds. */
export function reasonHelp(kind: string, t?: { ratio: number; large_group: number }): string {
  switch (kind) {
    case "public":
      return "Shared with everyone in the source system (anyone can find and open it).";
    case "domain":
      return "Shared with everyone at a company domain.";
    case "everyone":
      return "Granted to an “everyone” or “all users” group.";
    case "link":
      return "Has an organisation-wide or anonymous sharing link.";
    case "large_group":
      return `Granted to a group with ${t ? `${t.large_group} or more` : "many"} members.`;
    case "broad_reach":
      return `More than ${t ? `${Math.round(t.ratio * 100)}%` : "half"} of all people in the workspace can see it.`;
    default:
      return kind;
  }
}

export const reasonLabel = (kind: string): string => REASON_LABEL[kind as OverReasonKind] ?? kind.replace(/_/g, " ");

export const BROAD_LABEL: Record<string, string> = {
  public: "public",
  domain: "whole domain",
  everyone: "everyone group",
  link: "sharing link",
  large_group: "large group",
};

export const DECISION_LABEL: Record<string, string> = {
  allowed: "An allow entry matches",
  denied: "A deny entry matches",
  no_matching_allow: "No allow entry matches",
  no_acl: "The document has no permissions",
  deleted: "The document is deleted",
  user_inactive: "The person is inactive",
};

export const pct = (ratio: number) => `${Math.round(Math.max(0, Math.min(1, ratio)) * 100)}%`;

/** "purchase_order" → "purchase order"; "(none)" → "no type yet". */
export const docTypeLabel = (t: string | null | undefined) => (!t || t === "(none)" ? "no type yet" : t.replace(/_/g, " "));

/**
 * The href for a document's source link: absolute http(s) with a host only (no javascript:, file:, mailto:,
 * relative or protocol-relative). Everything else is shown as text and never becomes a link.
 */
export function sourceHref(uri: unknown): string | null {
  if (typeof uri !== "string") return null;
  const raw = uri.trim();
  if (!/^https?:\/\//i.test(raw) || /[\s\u0000-\u001f\u007f]/.test(raw)) return null;
  try {
    const u = new URL(raw);
    return (u.protocol === "http:" || u.protocol === "https:") && u.hostname ? u.href : null;
  } catch {
    return null;
  }
}

/** An internal route from the API (setup checklist): only same-app absolute paths. */
export const internalHref = (href: string | null | undefined): string | null =>
  href && href.startsWith("/") && !href.startsWith("//") && !href.includes("\\") ? href : null;

// ---------- setup checklist ----------

export const SETUP_STATUS: Record<SetupStatus, { label: string; tone: Tone; action: string }> = {
  done: { label: "Done", tone: "ok", action: "Review" },
  warn: { label: "Needs a look", tone: "warn", action: "Check" },
  todo: { label: "To do", tone: "muted", action: "Fix this" },
};

/** The first step still to do (the one the checklist points at). */
export function nextStep<T extends { status: SetupStatus; optional?: boolean }>(steps: T[]): T | null {
  return steps.find((s) => s.status === "todo" && !s.optional) ?? steps.find((s) => s.status === "todo") ?? null;
}

// ---------- audit ----------

export interface AuditForm {
  actor: string;
  action: string;
  since: string;
  until: string;
}
export const blankAuditForm: AuditForm = { actor: "", action: "", since: "", until: "" };

export const auditFormFilters = (f: AuditForm): AuditFilters => ({
  actor: f.actor.trim() || undefined,
  action: f.action || undefined,
  since: localToIso(f.since),
  until: localToIso(f.until),
});

/** Path of an audit export with the on-screen filters (the export is audited server-side). */
export function auditExportPath(format: "csv" | "json", f: AuditFilters, limit = 100000): string {
  return `/v1/tenant/audit.${format}${qs({ ...f, limit: Math.min(100000, Math.max(1, limit)) })}`;
}

/** File name for an export: audit-2026-12-17.csv. */
export const exportFileName = (format: "csv" | "json", now = new Date()) => `audit-${now.toISOString().slice(0, 10)}.${format}`;

/** Compact `k=v · k=v` text of an audit row's details (values JSON-ish, long ones cut). */
export function detailsText(d: Record<string, unknown> | null | undefined, max = 120): string {
  if (!d) return "";
  const parts = Object.entries(d).map(([k, v]) => {
    const s = v === null || v === undefined ? "none" : typeof v === "object" ? JSON.stringify(v) : String(v);
    return `${k}=${s}`;
  });
  const out = parts.join(" · ");
  return out.length > max ? `${out.slice(0, max - 1)}…` : out;
}

// ---------- models ----------

/** T1 strongest … T3 weakest; null when unknown. */
export const tierRank = (t: string | null | undefined): number | null => {
  const m = /^T(\d)$/.exec(t ?? "");
  return m ? Number(m[1]) : null;
};

export const PROBE_LABEL: Record<string, string> = {
  text: "Text",
  tool_round_trip: "Tool round trip",
  parallel_tools: "Parallel tools",
  agent_tool_call: "Agent tool call",
  structured: "Structured output",
};
export const probeLabel = (k: string) => PROBE_LABEL[k] ?? k.replace(/_/g, " ");

/** Plain-language text for a failed doctor run. */
export function doctorErrorText(e: { status?: number; code?: string; message?: string } | null | undefined): string | null {
  if (!e) return null;
  switch (e.code) {
    case "doctor_running":
      return "Another doctor run is in progress. Only one runs at a time; try again when it finishes.";
    case "doctor_disabled":
      return "The doctor is turned off for this deployment, so models cannot be checked from here.";
    case "unknown_model":
      return "This model is not in the deployment's model list any more. Reload the page.";
    case "doctor_failed":
      return `Could not reach the model's endpoint${e.message ? `: ${e.message}` : "."}`;
  }
  if (e.status === 502) return `Could not reach the model's endpoint${e.message ? `: ${e.message}` : "."}`;
  return e.message ?? "The doctor run failed.";
}
