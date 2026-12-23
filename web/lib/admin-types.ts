// Response shapes of the admin console endpoints.
// Fields the backend may add are ignored; optional fields are tolerated when missing.

import type { AuditRow } from "./types";

// ---------- 1. models ----------

export type ModelTier = "T1" | "T2" | "T3";

export interface ModelRoute {
  stage: string;
  tier: string;
  model: string;
  max_tokens?: number | null;
  effort?: string | null;
  endpoint?: string | null;
  model_tier: ModelTier | string | null;
  min_tier: ModelTier | string | null;
  local: boolean;
  priced?: boolean;
  /** False when the cell appears in `problems`. */
  ok: boolean;
}

export type DoctorProbes = Record<string, boolean>;

export interface DoctorResult {
  tier: string | null;
  declared_tier?: string | null;
  at: string | null;
  structured_mode?: string | null;
  parallel_tools?: boolean | null;
  context_tokens?: number | null;
  probes: DoctorProbes;
  reasons: string[];
}

export interface ModelInfo {
  name: string;
  endpoint: string;
  provider?: string | null;
  local: boolean;
  model_class?: string | null;
  declared_tier: string | null;
  effective_tier: string | null;
  context_tokens?: number | null;
  priced?: boolean;
  used_by: string[];
  doctor: DoctorResult | null;
  /** The doctor measured a weaker tier than declared. */
  below_declared?: boolean;
}

export interface ModelEndpoint {
  name: string;
  provider?: string | null;
  platform?: string | null;
  local: boolean;
  host?: string | null;
  residency?: string | null;
}

export interface ModelsReport {
  preset: string | null;
  local_models_only: boolean;
  pinned: string | null;
  problems: string[];
  stages: string[];
  tiers: string[];
  routes: ModelRoute[];
  models: ModelInfo[];
  endpoints?: ModelEndpoint[];
  doctor: { enabled: boolean; results_file?: boolean; running: string | null };
  /** Rev 2: the routing config was refused; routes/models/endpoints are empty and problems = [error]. */
  error?: string | null;
}

export interface DoctorRun {
  result: DoctorResult & { model: string; endpoint?: string; calls?: number };
  saved: boolean;
}

// ---------- 2. connector permission status ----------

export interface ConnectorPermission {
  id: string;
  name: string;
  kind: string;
  status?: string | null;
  paused?: boolean;
  documents: number;
  documents_without_acl: number;
  broad_documents: number;
  principals_referenced: number;
  principals_resolved: number;
  principals_unresolved: number;
  last_acl_sync_at: string | null;
  last_sync_status: "completed" | "failed" | "running" | string | null;
  last_sync_error: string | null;
  skipped_total: number;
  skip_reasons: Record<string, number>;
}

export interface UnresolvedPrincipal {
  key: string;
  effect: "allow" | "deny";
  documents: number;
  connectors: { id: string; name: string }[];
}

export interface IdentityCounts {
  users: number;
  groups: number;
  external: number;
  memberships: number;
  epoch?: number;
}

export interface DirectoryRun {
  id?: string;
  task_id?: string | null;
  dry_run?: boolean;
  status: "running" | "completed" | "failed" | "cancelled" | string;
  stats?: Record<string, unknown> | null;
  errors?: unknown[] | null;
  started_at: string | null;
  finished_at: string | null;
}

/** Directory sync status item (contract rev 2); loosely typed on purpose. Newest run first. */
export interface DirectorySource {
  source: string;
  schedule_cron?: string | null;
  paused?: boolean;
  created_at?: string | null;
  updated_at?: string | null;
  next_fire_at?: string | null;
  last_fired_at?: string | null;
  runs?: DirectoryRun[] | null;
}

export interface AccessConnectorsReport {
  connectors: ConnectorPermission[];
  unresolved: UnresolvedPrincipal[];
  unresolved_total: number;
  identity: IdentityCounts;
  directory: DirectorySource[];
}

// ---------- 3. coverage ----------

export interface CoverageType {
  doc_type: string;
  documents: number;
  ok: number;
  pending: number;
  failed: number;
  skipped: number;
  unclassified: number;
  missing: number;
  stale: number;
}

export interface CoverageReport {
  documents: number;
  connectors: { id: string; name: string; kind: string; documents: number; by_type: Record<string, number> }[];
  types: CoverageType[];
  facts: { total: number; verified: number; unverified: number; disputed: number };
  failed: { doc_id: string; title: string | null; doc_type: string | null; error: string | null; updated_at: string | null }[];
  unverified_samples: { doc_id: string; title: string | null; field: string; reason: string | null }[];
  index: {
    backend: string;
    lexical: string;
    writers: string[];
    reindex_pending: number;
    stale: number;
    last_indexed_at: string | null;
    error?: string | null;
  };
}

// ---------- 4. audit ----------

/** A normalised audit row; the admin-console fields (target, details, chain) are optional on AuditRow. */
export type AuditEntry = AuditRow;

export interface AuditVerify {
  ok: boolean;
  rows: number;
  head_seq?: number | null;
  redacted?: number;
  problems: string[];
}

// ---------- 5. erasure and retention ----------

export type ErasureState = "scheduled" | "running" | "completed" | "failed" | "cancelled";
export type ErasureReason = "source_deleted" | "admin_request" | "retention" | "subject_request";

export interface ErasureStore {
  store: string;
  kind?: string | null;
  tables?: string[] | null;
  purged: number;
  at: string | null;
  remaining: number | null;
}

export interface ErasureReceipt {
  version?: number;
  request_id: string;
  kind: string;
  reason: string;
  subject_key: string;
  requested_by: string | null;
  requested_at: string;
  due_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  within_sla: boolean | null;
  stores: ErasureStore[];
  purged_total: number;
  not_covered: string[];
}

export interface ErasureRequest {
  id: string;
  kind: "document" | "user";
  reason: ErasureReason | string;
  state: ErasureState | string;
  subject_key: string;
  subject: Record<string, unknown> | null;
  requested_by: string | null;
  requested_at: string;
  run_after?: string | null;
  due_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  overdue: boolean;
  error: string | null;
  receipt: ErasureReceipt | null;
  receipt_digest: string | null;
}

export interface ErasureVerify {
  request_id: string;
  digest_ok: boolean;
  receipt_digest: string | null;
  subject_matches: boolean | null;
  remaining: Record<string, number> | null;
  verified: boolean | null;
}

export interface Tombstone {
  connector_id: string;
  connector_name: string | null;
  source_key: string;
  persistent: boolean;
  request_id: string | null;
  request_state: string | null;
  created_at: string;
}

export type RetentionKind = "runs" | "superseded_versions" | "deleted_documents" | "unseen_documents" | "legal_hold";

export interface RetentionPolicy {
  kind: RetentionKind | string;
  connector_id: string | null;
  days: number | null;
  updated_by?: string | null;
  updated_at?: string | null;
}

export interface RetentionReport {
  policies: RetentionPolicy[];
  defaults: Record<string, number | null>;
  erasure_sla_hours: number;
}

// ---------- 6. SCIM tokens ----------

export interface ScimToken {
  id: string;
  prefix: string;
  source: string;
  label: string | null;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
}

export interface ScimTokenCreated {
  id: string;
  token: string;
  prefix: string;
  source: string;
  label: string | null;
  created_at: string;
  scim_base_path?: string;
}

// ---------- 7. access explain and audience ----------

export interface AccessDocument {
  doc_id: string;
  title: string | null;
  uri: string | null;
  connector_id: string | null;
  connector_name: string | null;
  deleted?: boolean;
  acl_set_id?: number | null;
}

export interface AccessPrincipal {
  key: string;
  kind: "user" | "group" | "external" | string;
  display_name: string | null;
  state?: "active" | "inactive" | string;
  has_account?: boolean;
  members?: number | null;
}

export type BroadKind = "public" | "domain" | "everyone" | "link" | "large_group";

export interface AclEntry {
  key: string;
  kind: string;
  display_name: string | null;
  resolved: boolean;
  matched: boolean;
  broad: BroadKind | string | null;
  effect?: "allow" | "deny";
  /** Users holding this key. */
  reach?: number | null;
}

export interface PathHop {
  key: string;
  display_name: string | null;
  kind: string;
  source: string | null;
}

export interface AccessPath {
  effect: "allow" | "deny";
  key: string;
  via: PathHop[];
  special: "public" | "domain" | null;
}

export type AccessDecision = "allowed" | "denied" | "no_matching_allow" | "no_acl" | "deleted" | "user_inactive";

export interface AccessExplain {
  user: {
    key: string;
    email: string | null;
    display_name: string | null;
    state?: string | null;
    has_account?: boolean;
    role?: string | null;
    known: boolean;
  };
  document: AccessDocument;
  visible: boolean;
  decision: AccessDecision | string;
  summary: string;
  allow: AclEntry[];
  deny: AclEntry[];
  paths: AccessPath[];
  asker_can_see?: boolean;
  /** Rev 2: false when the explanation disagrees with the authoritative check (then `visible` is authoritative). */
  consistent?: boolean;
  effective_keys?: number;
}

export interface AudienceGrant {
  key: string;
  effect: "allow" | "deny";
  kind: string;
  display_name: string | null;
  resolved: boolean;
  reach: number;
  broad: BroadKind | string | null;
}

export interface Audience {
  document: AccessDocument;
  population: number;
  count: number;
  ratio: number;
  grants: AudienceGrant[];
  users: { key: string; email: string | null; display_name: string | null; has_account: boolean }[];
  next_offset: number | null;
}

// ---------- 8. overshared report ----------

export type OverReasonKind = BroadKind | "broad_reach";

export interface OversharedItem {
  doc_id: string;
  title: string | null;
  uri: string | null;
  connector_id: string | null;
  connector_name: string | null;
  connector_kind: string | null;
  doc_type: string | null;
  reach: number;
  ratio: number;
  score: number;
  reasons: { kind: OverReasonKind | string; key: string | null; reach: number | null }[];
  sensitivity: { kind: string; value: string }[];
  sensitive: boolean;
}

export interface OversharedReport {
  population: number;
  threshold: { ratio: number; large_group: number };
  summary: { documents: number; flagged: number; sensitive_flagged: number; by_reason: Record<string, number> };
  total: number;
  items: OversharedItem[];
  next_offset: number | null;
}

export interface OversharedQuery {
  offset?: number;
  limit?: number;
  connector_id?: string;
  min_ratio?: number;
  sensitive_only?: boolean;
}

// ---------- 9. access probes ----------

export interface AccessProbe {
  id: string;
  user_key: string;
  doc_id: string;
  doc_title: string | null;
  expect: "deny" | "allow";
  note: string | null;
  last_result: "pass" | "fail" | "error" | null;
  last_visible: boolean | null;
  last_checked_at: string | null;
  created_at: string;
}

export interface ProbeList {
  items: AccessProbe[];
  passed: number;
  failed: number;
  unchecked: number;
}

// ---------- 10. pilot setup checklist ----------

export type SetupStatus = "done" | "todo" | "warn";

export interface SetupStep {
  id: string;
  title: string;
  status: SetupStatus;
  detail: string | null;
  href: string | null;
  optional?: boolean;
}

export interface SetupReport {
  steps: SetupStep[];
  done: number;
  total: number;
}
