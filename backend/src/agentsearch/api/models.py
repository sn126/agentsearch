"""Typed response models shared by the routers."""
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

Id = Annotated[str, BeforeValidator(str)]  # ids arrive as UUIDs from the database


class ErrorBody(BaseModel):
    code: str = Field(description="stable machine-readable code, e.g. not_found, forbidden, budget_exhausted")
    message: str
    details: Any | None = Field(default=None, description="extra context, e.g. the validation error list")


class ErrorResponse(BaseModel):
    """The one error envelope used by every non-2xx response."""
    error: ErrorBody


def errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    desc = {400: "Bad request", 401: "Missing or invalid credentials", 402: "Budget exhausted", 403: "Not allowed",
            404: "Not found", 409: "Conflict", 422: "Invalid request", 502: "Upstream unavailable",
            503: "Service unavailable"}
    return {c: {"model": ErrorResponse, "description": desc.get(c, "Error")} for c in codes}


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")


class ServiceInfo(BaseModel):
    name: str
    version: str
    docs: str
    llms: str


class Ok(BaseModel):
    ok: bool


class MeOut(BaseModel):
    tenant_id: Id
    user_id: Id
    email: str
    role: str
    kind: Literal["human", "service"] = Field(description="'service' for service accounts (never admin)")
    scopes: list[str] = Field(description="scopes of the key used for this request; ['*'] = everything")
    principals: list[str]
    auth: Literal["key", "session"] = Field(default="key", description="API key or SSO session token")
    session_expires_at: datetime | None = Field(default=None, description="when the SSO session ends")
    workspace: str | None = Field(default=None, description="the workspace (tenant) name")
    signed_in_via: Literal["key", "sso", "google"] | None = Field(
        default=None, description="how this browser signed in: API key, workspace SSO or Google")


class RunCreated(BaseModel):
    run_id: Id


class InstantSource(Loose):
    """An instant search result, numbered like the run's sources (the same `source` events replay on the stream)."""
    sid: str
    doc_id: str
    doc_version: int
    chunk_ids: list[str] = []
    title: str
    uri: str | None = None
    excerpt: str = ""
    label: str | None = None
    source_name: str | None = None
    source_kind: str | None = None
    external_url: str | None = None


class MessageAccepted(BaseModel):
    run_id: Id
    session_id: Id
    path: Literal["quick", "research"] | None = Field(
        default=None, description="quick: one fast cited answer from the instant sources; research: the agent loop")
    reason: str | None = Field(default=None, description="why this path, e.g. lookup, enumeration, count, requested")
    sources: list[InstantSource] = Field(default_factory=list,
                                         description="instant search results (as the caller), shown before any answer")
    search_ms: float | None = None


class RunError(BaseModel):
    code: str
    message: str


class RunOut(Loose):
    id: Id
    kind: str
    session_id: Id | None = None
    parent_run_id: Id | None = None
    tier: str
    status: str
    input: Any = None
    output: Any = None
    basis: Any = None
    redaction: Any = None
    cost_usd: float
    error: RunError | None = None
    index_generation: str | None = None
    created_at: datetime
    finished_at: datetime | None = None
    timing: dict[str, Any] | None = Field(default=None, description=(
        "Only with ?debug=1 (tenant admins): per-run latency breakdown {total_ms, phases: {queue_ms, plan_ms, "
        "llm_ms, search_ms, retrieval_ms, rerank_ms, read_ms, verify_ms, finalize_ms, other_ms}, llm_calls, "
        "tools, tokens, has_emit_ts}. See agentsearch/timing.py."))


class RunCancelled(BaseModel):
    run_id: Id
    status: str


class ChatMessageOut(Loose):
    role: Literal["user", "assistant"]
    run_id: Id
    content: Any = None  # text, or {"redacted": true, ...} when access changed
    status: str | None = None
    tier: str | None = None
    basis: Any = None
    redaction: Any = None
    error: RunError | None = None
    cost_usd: float | None = None
    created_at: datetime | None = None
    finished_at: datetime | None = None
    # the run stopped at its tier's step or source limit: a higher tier could read more ("Continue with more sources")
    limit_reached: bool = False
    path: Literal["quick", "research"] | None = None  # quick answer or research loop (null for older runs)


class SessionOut(BaseModel):
    id: Id
    title: str
    active_run_id: Id | None = None
    created_at: datetime
    updated_at: datetime | None = None
    messages: list[ChatMessageOut] = []


class SessionRenamed(BaseModel):
    id: Id
    title: str


class SessionSummary(BaseModel):
    id: Id
    title: str
    active_run_id: Id | None = None
    created_at: datetime
    updated_at: datetime
    message_count: int = Field(description="user and assistant messages in the session")
    last_message_preview: str = Field(description="start of the caller's own last question (never answer text, "
                                                  "which is subject to read-time redaction)")


class SessionList(BaseModel):
    sessions: list[SessionSummary]
    next_cursor: str | None = Field(default=None, description="pass as ?cursor= for the next page; null at the end")


class MonitorOut(BaseModel):
    id: Id
    query: str
    webhook_url: str | None = None
    active: bool
    created_at: datetime


class MonitorList(BaseModel):
    monitors: list[MonitorOut]


class MonitorEvent(Loose):
    id: Id
    monitor_id: Id
    doc_id: Id
    doc_version: int | None = None
    created_at: datetime
    delivered_at: datetime | None = None
    attempts: int | None = None
    last_error: str | None = None


class MonitorEvents(BaseModel):
    events: list[MonitorEvent]


class MonitorNotification(BaseModel):
    id: Id
    monitor_id: Id
    query: str
    doc_id: str
    doc_version: int
    title: str
    created_at: datetime
    unread: bool


class MonitorNotifications(BaseModel):
    notifications: list[MonitorNotification]
    unread: int  # matches newer than the user's last "seen" mark


class ScopeUsage(BaseModel):
    scope: str
    limit_usd: float | None
    reserved_usd: float
    spent_usd: float
    absorbed_usd: float
    remaining_usd: float | None


class EffectiveBudget(BaseModel):
    scope: str
    limit_usd: float
    spent_usd: float
    reserved_usd: float
    remaining_usd: float


class BudgetOut(BaseModel):
    period: str
    scopes: list[ScopeUsage]
    effective: EffectiveBudget | None = Field(description="binding (lowest remaining) scope; null when unlimited")
    affordable_tiers: list[Literal["lite", "base", "core", "pro"]]


class SyncRunOut(BaseModel):
    id: Id
    connector_id: Id
    workflow_id: Id
    status: str
    docs_upserted: int
    docs_skipped: int = Field(description="files the connector could not index (see skip_reasons)")
    docs_unchanged: int = 0
    skip_reasons: dict[str, int] = Field(default_factory=dict)
    docs_deleted: int
    errors: Any
    started_at: datetime
    finished_at: datetime | None = None
    stats: dict[str, int] = Field(default_factory=dict, description="ingest counters and timings: listed, fetched, "
                                  "unchanged, downloaded, batches, fetch_ms, process_ms")


class SyncRuns(BaseModel):
    runs: list[SyncRunOut]


class LastRun(BaseModel):
    id: Id
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    docs_upserted: int
    docs_deleted: int
    docs_skipped: int = Field(0, description="files the connector could not index")
    docs_unchanged: int = Field(0, description="documents seen whose content was unchanged")
    skip_reasons: dict[str, int] = Field(default_factory=dict, description="docs_skipped by reason code")
    errors: int = Field(description="number of errors")
    error: str | None = Field(description="first error text, if any")


class SkippedFile(BaseModel):
    source_id: str
    title: str
    reason: str = Field(description="unsupported | too_large | export_refused | no_text | unreadable")
    detail: str | None = None
    uri: str | None = None
    content_type: str | None = None
    at: datetime = Field(description="start of the sync run that reported it")


class ConnectorDetails(BaseModel):
    connector_id: Id
    documents: int = Field(description="documents of this connector in the index now")
    runs: list[LastRun] = Field(description="recent sync runs, newest first (up to 20)")
    skipped_files: list[SkippedFile] = Field(description="files not indexed right now (up to 200)")
    skipped_total: int = Field(description="distinct files not indexed right now, as far as recent runs report")
    skip_reasons: dict[str, int] = Field(description="skipped_total by reason code")


class ConnectorOut(BaseModel):
    id: Id
    kind: Literal["files", "gdrive", "sharepoint", "smb"]
    name: str
    config: dict[str, Any]
    schedule_cron: str | None
    paused: bool
    status: str
    created_at: datetime
    last_run: LastRun | None = None
    next_run_at: datetime | None = None
    documents: int = Field(0, description="documents of this connector in the index now")


class FilesInfo(BaseModel):
    default_dir: str | None = Field(description="the workspace's own directory, always allowed")
    allowed_roots: list[str] = Field(description="extra roots the operator approved for this workspace")


class ConnectorList(BaseModel):
    connectors: list[ConnectorOut]
    files: FilesInfo


class SyncStarted(BaseModel):
    workflow_id: Id
    connector_id: Id


class SignupConfig(BaseModel):
    mode: str
    google_sign_in: bool = Field(default=False, description="whether Sign in with Google is available")


class SignupOut(Loose):
    tenant_id: Id
    user_id: Id
    api_key: str
    workspace: str
    budget_usd: float


class KeyOut(BaseModel):
    id: Id
    label: str | None = None
    prefix: str | None = None
    scopes: list[str] = Field(default=["*"], description="what the key may call; ['*'] = everything")
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


class KeyCreated(BaseModel):
    id: Id
    api_key: str
    prefix: str
    scopes: list[str] = ["*"]


class UserOut(BaseModel):
    id: Id
    email: str
    display_name: str | None = None
    role: str
    groups: list[str]
    created_at: datetime
    keys: int


class UserCreated(BaseModel):
    user_id: Id
    api_key: str


class UserPatched(BaseModel):
    id: Id
    email: str
    role: str
    groups: list[str]


class TenantOut(BaseModel):
    tenant_id: Id
    workspace: str
    status: str
    monthly_budget_usd: float | None
    effective_budget_usd: float
    period: str
    spent_usd: float
    reserved_usd: float


# ---- operator
class InviteCreated(BaseModel):
    id: Id
    code: str
    prefix: str
    max_uses: int
    expires_at: datetime | None
    budget_usd: float | None


class InviteOut(BaseModel):
    id: Id
    prefix: str | None
    note: str | None
    budget_usd: float | None
    max_uses: int
    uses: int
    expires_at: datetime | None
    created_at: datetime
    revoked_at: datetime | None


class InviteRevoked(BaseModel):
    id: Id
    revoked: bool


class OperatorTenantCreated(BaseModel):
    tenant_id: Id
    user_id: Id
    api_key: str


class OperatorTenant(BaseModel):
    id: Id
    workspace: str
    status: str
    created_at: datetime
    users: int
    monthly_budget_usd: float | None
    effective_budget_usd: float
    spent_usd_this_month: float = Field(description="sum of run costs this UTC month")
    budget_spent_usd: float = Field(description="budget ledger spend this month, for comparison")
    allowed_file_roots: list[str]


class OperatorTenantPatched(BaseModel):
    id: Id
    workspace: str
    status: str
    monthly_budget_usd: float | None
    effective_budget_usd: float
    allowed_file_roots: list[str]


class UsageTenant(BaseModel):
    id: Id
    workspace: str
    spent_usd: float
    runs: int


class UsageModel(BaseModel):
    model: str
    usd: float
    input_tokens: int
    output_tokens: int


class OperatorUsage(BaseModel):
    period: str
    total_usd: float
    tenants: list[UsageTenant]
    by_model: list[UsageModel]


# ---- access log (admin)
class AuditDocument(BaseModel):
    doc_id: str
    title: str | None = Field(description="null if the document no longer exists")


class AuditRow(BaseModel):
    id: int
    at: datetime
    seq: int = Field(description="position in this workspace's hash chain")
    actor_user_id: Id | None
    actor_email: str | None = Field(description="snapshot taken when the row was written (survives user deletion)")
    actor_label: str | None = Field(default=None, description="display name (or email) snapshot")
    actor_kind: Literal["human", "service", "operator", "scim", "system"]
    key_id: Id | None
    action: str = Field(description="access events (search, chat, document_read, ...) and admin events "
                                    "(role_changed, key_created, connector_updated, ...); see audit.ACTIONS")
    target_type: str | None = None
    target_id: str | None = None
    details: dict | None = None
    redacted_at: datetime | None = Field(default=None, description="payload redacted by an erasure")
    entry_hash: str
    query: str | None
    run_id: Id | None
    doc_ids: list[str]
    documents: list[AuditDocument]
    denied_count: int = Field(description="candidates dropped by the access check (not returned)")
    request_id: str | None


class AuditVerifyOut(BaseModel):
    tenant_id: str
    ok: bool
    rows: int
    redacted: int
    first_seq: int | None
    head_seq: int
    pruned_seq: int
    anchors_checked: int
    problems: list[str]


class AuditPage(BaseModel):
    items: list[AuditRow]
    next_cursor: str | None = Field(description="pass as ?cursor= for the next page; null on the last page")


# ---- service accounts (admin)
Scope = Literal["search", "extract", "research", "chat", "monitors", "connectors:read", "*"]


class ServiceKeyOut(BaseModel):
    id: Id
    prefix: str | None
    label: str | None
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


class ServiceAccountOut(BaseModel):
    id: Id
    name: str
    email: str = Field(description="handle `name@service.<workspace>`; the `user:<email>` ACL principal")
    display_name: str | None
    groups: list[str]
    scopes: list[str] = Field(description="scopes given to NEW keys; each key lists its own")
    monthly_budget_usd: float | None
    spent_usd_this_month: float = Field(description="sum of run costs this UTC month")
    created_at: datetime
    last_used_at: datetime | None = Field(description="latest use of any of its keys")
    keys: list[ServiceKeyOut]


class ServiceAccountCreated(BaseModel):
    user_id: Id
    email: str
    key_id: Id
    api_key: str = Field(description="shown once")
    scopes: list[str]


class ServiceKeyCreated(BaseModel):
    id: Id
    user_id: Id
    api_key: str = Field(description="shown once")
    prefix: str
    scopes: list[str]


# ---- operator status and key revocation
class FiringAlert(BaseModel):
    key: str
    rule: str
    severity: str
    message: str
    details: dict[str, Any]
    first_fired_at: datetime | None
    last_seen_at: datetime


class OperatorStatus(BaseModel):
    alerts: list[FiringAlert]
    components: dict[str, Any] = Field(
        description="postgres, opensearch, valkey, tasks (task queue backlog), tei_embed, tei_rerank, tei_rerank_fast: 'ok' or a "
                    "status/error string; projector_lag_seconds: number or null")
    last_evaluated_at: datetime | None = Field(description="when the alert evaluator last ran (null: never)")


class KeysRevoked(BaseModel):
    tenant_id: Id
    revoked: int
