// Typed client for the agentsearch public API.
// TODO(openapi): generate these bindings with `openapi-typescript` from the backend's /openapi.json
// once the routers settle, and keep only the normalisers below.

import { API_URL } from "./basePath";
import { getCsrf, getSession, markSessionExpired, markUnreachable, setSignedIn, setSignedOut } from "./auth";
import { mockFetch } from "./mock";
import { auditParams, normaliseAudit } from "./audit";
import { auditExportPath, qs } from "./admin";
import { normaliseServiceAccount } from "./scopes";
import { followRunEvents, terminalEventsFor } from "./sse";
import { TIERS } from "./types";
import type {
  Basis,
  BudgetInfo,
  BudgetRow,
  Connector,
  ConnectorCreate,
  ConnectorManifest,
  DiagnoseRequest,
  DiagnoseResult,
  HandoffCreate,
  HandoffCreated,
  HandoffPublic,
  HandoffRow,
  OAuthStart,
  ConnectorList,
  ConnectorPatch,
  ConnectorDetails,
  ConnectorRun,
  AnswerPath,
  ChatMessage,
  ChatMode,
  ChatSession,
  ChatSessionDetail,
  DocumentView,
  Onboarding,
  SessionPage,
  Citation,
  ApiKeyRow,
  AuthSession,
  SsoConfig,
  SsoSave,
  SsoTestResult,
  AuditFilters,
  AuditPage,
  ServiceAccountCreate,
  ServiceAccountPatch,
  CreatedKey,
  FieldBasis,
  Me,
  Member,
  Role,
  SignupRequest,
  SignupResponse,
  TenantInfo,
  Monitor,
  MonitorEvent,
  MonitorNotifications,
  Run,
  RunError,
  RunEvent,
  SearchRequest,
  SearchResponse,
  SendResult,
  Source,
  SuggestResponse,
  Tier,
} from "./types";
import type {
  AccessConnectorsReport,
  AccessDocument,
  AccessExplain,
  AccessPrincipal,
  AccessProbe,
  Audience,
  AuditVerify,
  CoverageReport,
  DoctorRun,
  ErasureRequest,
  ErasureVerify,
  ModelsReport,
  OversharedQuery,
  OversharedReport,
  ProbeList,
  RetentionReport,
  ScimToken,
  ScimTokenCreated,
  SetupReport,
  Tombstone,
} from "./admin-types";

export const MOCK = process.env.NEXT_PUBLIC_MOCK === "1";
export { API_URL };

const fetchImpl: typeof fetch = MOCK ? mockFetch : (...a) => fetch(...a);

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    /** `error.details`, or the extra fields next to code/message (402 budget_exhausted). */
    readonly details?: Record<string, unknown>,
  ) {
    super(message);
  }
}

/** Session cookie (`as_session`, HttpOnly) carries the credential: every API call sends it, none sends a token. */
const CREDENTIALS: RequestCredentials = "include";
const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

/**
 * React to auth failures centrally: 401 session_expired shows the expired notice everywhere; any other 401 on a
 * cookie-authenticated call means the session is gone (revoked, signed out elsewhere): fall back to sign-in.
 */
function noteAuth(e: ApiError, anonymous: boolean): ApiError {
  if (anonymous || e.status !== 401) return e;
  if (e.code === "session_expired") markSessionExpired();
  else if (getSession().status === "signed_in") setSignedOut();
  return e;
}

async function parseError(res: Response, text: string): Promise<ApiError> {
  let json: unknown = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    /* non-JSON body */
  }
  const err = (json as { error?: { code?: string; message?: string; details?: unknown }; detail?: unknown } | null) ?? null;
  const code = err?.error?.code ?? `http_${res.status}`;
  const message = err?.error?.message ?? (typeof err?.detail === "string" ? err.detail : text || res.statusText);
  const { code: _c, message: _m, details, ...extra } = (err?.error ?? {}) as Record<string, unknown>;
  void _c;
  void _m;
  const d = details && typeof details === "object" ? (details as Record<string, unknown>) : extra;
  return new ApiError(res.status, code, message, Object.keys(d).length ? d : undefined);
}

type RequestOpts = { anonymous?: boolean; signal?: AbortSignal; accept?: string };

/**
 * One API call. Sends the session cookie (anonymous calls omit it), and on unsafe methods the in-memory
 * X-CSRF-Token (fetched from GET /v1/auth/session when not known yet). A 403 csrf_failed refetches the
 * token and retries once.
 */
async function rawRequest(method: string, path: string, body: unknown, opts: RequestOpts = {}): Promise<{ res: Response; text: string }> {
  const anonymous = !!opts.anonymous;
  const unsafe = !SAFE_METHODS.has(method.toUpperCase());
  const send = async (csrf: string | null) => {
    const headers: Record<string, string> = {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (opts.accept) headers.Accept = opts.accept;
    if (unsafe && !anonymous && csrf) headers["X-CSRF-Token"] = csrf;
    let res: Response;
    try {
      res = await fetchImpl(`${API_URL}${path}`, {
        method,
        headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
        signal: opts.signal,
        credentials: anonymous ? "omit" : CREDENTIALS,
      });
    } catch (e) {
      if (opts.signal?.aborted) throw e; // the caller cancelled: not a network failure
      throw new ApiError(0, "network", `Cannot reach the API at ${API_URL} (${(e as Error).message})`);
    }
    return { res, text: res.status === 204 ? "" : await res.text() };
  };
  let csrf: string | null = null;
  if (unsafe && !anonymous) {
    csrf = getCsrf();
    if (!csrf && getSession().status === "unknown") csrf = await ensureCsrf();
  }
  let out = await send(csrf);
  if (unsafe && !anonymous && out.res.status === 403) {
    const e = await parseError(out.res, out.text);
    if (e.code === "csrf_failed") {
      const fresh = await refreshSession();
      if (fresh) out = await send(fresh);
    }
  }
  if (!out.res.ok) throw noteAuth(await parseError(out.res, out.text), anonymous);
  return out;
}

async function request<T>(method: string, path: string, body?: unknown, opts?: RequestOpts): Promise<T> {
  const { res, text } = await rawRequest(method, path, body, opts);
  if (res.status === 204 || !text) return (res.status === 204 ? undefined : null) as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    return null as T; // non-JSON body
  }
}

/** GET a text body (CSV). Errors are parsed like `request`. */
async function requestText(path: string): Promise<string> {
  return (await rawRequest("GET", path, undefined)).text;
}

// ---------- session (cookie) lifecycle ----------

type SessionBody = { signed_in: boolean; csrf_token: string; expires_at?: string | null; via?: string | null };

let inflight: Promise<string | null> | null = null;

/**
 * GET /v1/auth/session: updates the session store and returns the CSRF token (null when signed out).
 * Concurrent callers share one request.
 */
export function refreshSession(): Promise<string | null> {
  inflight ??= (async () => {
    try {
      const { res, text } = await fetchImpl(`${API_URL}/v1/auth/session`, { method: "GET", credentials: CREDENTIALS, cache: "no-store" }).then(
        async (r) => ({ res: r, text: await r.text() }),
      );
      if (res.ok) {
        const b = JSON.parse(text) as SessionBody;
        if (b?.signed_in && b.csrf_token) {
          setSignedIn(b);
          return b.csrf_token;
        }
        setSignedOut();
        return null;
      }
      const e = await parseError(res, text);
      if (e.status === 401 && e.code === "session_expired") markSessionExpired();
      else setSignedOut();
      return null;
    } catch {
      markUnreachable();
      return null;
    } finally {
      inflight = null;
    }
  })();
  return inflight;
}

const ensureCsrf = () => refreshSession();

export type KeySignIn = "ok" | "invalid" | "network";

/**
 * POST /v1/auth/session {api_key}: the server mints a session bound to the key and sets the cookie.
 * The key itself is never stored in the browser.
 */
export async function signInWithKey(apiKey: string): Promise<KeySignIn> {
  let res: Response;
  try {
    res = await fetchImpl(`${API_URL}/v1/auth/session`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_key: apiKey }),
      credentials: CREDENTIALS,
    });
  } catch {
    return "network";
  }
  const text = await res.text();
  if (res.ok) {
    try {
      const b = JSON.parse(text) as SessionBody;
      setSignedIn(b, true);
      return "ok";
    } catch {
      return "network";
    }
  }
  if (res.status === 401 || res.status === 400 || res.status === 422) return "invalid";
  return "network";
}

/** Revoke the server session and clear the cookie; this browser is signed out even if the call fails. */
export async function signOut(): Promise<void> {
  await request<void>("POST", "/v1/auth/signout").catch(() => undefined);
  setSignedOut();
}

// ---------- normalisers (tolerate small shape differences while the backend is in flight) ----------

function normaliseCitation(c: unknown): Citation {
  if (typeof c === "string") return { sid: c, doc_id: "", doc_version: 0, excerpt: undefined };
  return c as Citation;
}

/** Accepts the stored dict form or the model's list form `[{field, citations, ...}]`. */
export function normaliseBasis(b: unknown): Basis | null {
  if (!b) return null;
  const out: Basis = {};
  const put = (field: string, v: Partial<FieldBasis> & { citations?: unknown[] }) => {
    out[field] = {
      citations: (v.citations ?? []).map(normaliseCitation),
      reasoning: v.reasoning ?? "",
      confidence: v.confidence ?? "medium",
    };
  };
  if (Array.isArray(b)) for (const item of b) put(String(item.field), item);
  else for (const [k, v] of Object.entries(b as Record<string, FieldBasis>)) put(k, v);
  return out;
}

export function normaliseRunError(e: unknown): RunError | null {
  if (!e) return null;
  if (typeof e === "string") return { code: "run_failed", message: e };
  const o = e as Partial<RunError>;
  return { code: o.code ?? "run_failed", message: o.message ?? "" };
}

function runToMessages(run: Run & { message?: string }): ChatMessage[] {
  const input = run.input as { message?: string } | string | undefined;
  const userText = typeof input === "string" ? input : (input?.message ?? run.message ?? "");
  const out = (run.output ?? {}) as { answer?: unknown; path?: unknown };
  return [
    { key: `${run.id}:u`, role: "user", content: userText },
    {
      key: `${run.id}:a`,
      role: "assistant",
      run_id: run.id,
      status: run.status,
      content: (out.answer ?? null) as ChatMessage["content"],
      error: normaliseRunError(run.error),
      basis: normaliseBasis(run.basis),
      sources: run.sources,
      path: asPath(out.path),
    },
  ];
}

const asPath = (v: unknown): AnswerPath | undefined => (v === "quick" || v === "research" ? v : undefined);

/** The 202 of a chat send; tolerates an older backend that returns only `run_id`. */
export function normaliseSend(raw: Partial<SendResult> & { run_id: string }, sessionId: string | null): SendResult {
  return {
    run_id: raw.run_id,
    session_id: raw.session_id ?? sessionId ?? "",
    path: asPath(raw.path),
    reason: typeof raw.reason === "string" ? raw.reason : undefined,
    sources: Array.isArray(raw.sources) ? raw.sources : [],
  };
}

type RawSession = ChatSession & { messages?: Record<string, unknown>[]; runs?: Run[] };

export function normaliseSession(raw: RawSession): ChatSessionDetail {
  let messages: ChatMessage[] = [];
  if (Array.isArray(raw.runs)) {
    messages = raw.runs.flatMap(runToMessages);
  } else if (Array.isArray(raw.messages)) {
    messages = raw.messages.flatMap((m, i): ChatMessage[] => {
      if (m.run && typeof m.run === "object") return runToMessages(m.run as Run);
      if (!("role" in m) && "kind" in m) return runToMessages(m as unknown as Run);
      const role = m.role === "user" ? "user" : "assistant";
      const output = m.output as { answer?: unknown; path?: unknown } | undefined;
      return [
        {
          key: String(m.id ?? `${i}`),
          role,
          content: (m.content ?? output?.answer ?? null) as ChatMessage["content"],
          run_id: (m.run_id as string | undefined) ?? undefined,
          status: m.status as ChatMessage["status"],
          error: normaliseRunError(m.error),
          basis: normaliseBasis(m.basis),
          sources: m.sources as Source[] | undefined,
          tier: TIERS.includes(m.tier as Tier) ? (m.tier as Tier) : undefined,
          limit_reached: m.limit_reached === true || (output as { limit_reached?: unknown } | undefined)?.limit_reached === true,
          path: asPath(m.path ?? output?.path),
        },
      ];
    });
  }
  return {
    id: raw.id,
    title: raw.title ?? null,
    active_run_id: raw.active_run_id ?? null,
    created_at: raw.created_at,
    messages,
  };
}

export function normaliseBudget(raw: unknown): BudgetInfo {
  const o = (raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {}) as Record<string, unknown>;
  let rows: BudgetRow[] = [];
  if (Array.isArray(raw)) rows = raw as BudgetRow[];
  else {
    for (const k of ["budgets", "scopes", "rows"]) if (Array.isArray(o[k])) rows = o[k] as BudgetRow[];
    if (!rows.length && "spent_usd" in o) rows = [{ scope: String(o.scope ?? "user"), ...(o as object) } as BudgetRow];
  }
  const eff = o.effective && typeof o.effective === "object" ? (o.effective as BudgetInfo["effective"]) : null;
  const aff = Array.isArray(o.affordable_tiers) ? (o.affordable_tiers as Tier[]) : null;
  return { rows, effective: eff, affordable_tiers: aff };
}

const unwrap = <T>(raw: unknown, key: string): T[] =>
  Array.isArray(raw) ? (raw as T[]) : (((raw as Record<string, unknown>)?.[key] as T[]) ?? []);

// ---------- endpoints ----------

export const api = {
  me: () => request<Me>("GET", "/v1/me"),

  // ---- SSO (contract item 8) ----
  signout: () => request<void>("POST", "/v1/auth/signout"),
  listSessions: async () => unwrap<AuthSession>(await request<unknown>("GET", "/v1/auth/sessions"), "sessions"),
  revokeSession: (id: string) => request<void>("DELETE", `/v1/auth/sessions/${encodeURIComponent(id)}`),
  ssoConfig: () => request<SsoConfig>("GET", "/v1/tenant/sso"),
  saveSso: (v: SsoSave) => request<SsoConfig>("PUT", "/v1/tenant/sso", v),
  deleteSso: () => request<void>("DELETE", "/v1/tenant/sso"),
  testSso: (issuer?: string) => request<SsoTestResult>("POST", "/v1/tenant/sso/test", issuer ? { issuer } : undefined),
  signupConfig: () => request<{ mode: string; google_sign_in?: boolean }>("GET", "/v1/signup/config"),
  /** Sets the session cookie for the chosen workspace (no token in the body). */
  googleChoose: (ticket: string, workspace: string) =>
    request<{ return_to: string; workspace: string }>("POST", "/v1/auth/google/choose", { ticket, workspace }),
  signup: (req: SignupRequest) => request<SignupResponse>("POST", "/v1/signup", req),

  listKeys: async () => unwrap<ApiKeyRow>(await request<unknown>("GET", "/v1/keys"), "keys"),
  createKey: (label?: string) => request<CreatedKey>("POST", "/v1/keys", label ? { label } : {}),
  revokeKey: (id: string) => request<void>("DELETE", `/v1/keys/${id}`),

  tenant: () => request<TenantInfo>("GET", "/v1/tenant"),
  listMembers: async () => unwrap<Member>(await request<unknown>("GET", "/v1/tenant/users"), "users"),
  addMember: (v: { email: string; groups: string[]; role: Role }) =>
    request<{ user_id: string; api_key: string }>("POST", "/v1/tenant/users", v),
  patchMember: (id: string, v: { groups?: string[]; role?: Role }) =>
    request<unknown>("PATCH", `/v1/tenant/users/${id}`, v),
  deleteMember: (id: string) => request<void>("DELETE", `/v1/tenant/users/${id}`),

  audit: async (f: AuditFilters, cursor?: string | null): Promise<AuditPage> =>
    normaliseAudit(await request<unknown>("GET", `/v1/tenant/audit${auditParams(f, cursor)}`)),
  auditCsv: (f: AuditFilters) => requestText(`/v1/tenant/audit.csv${auditParams(f)}`),
  /** Export with a row limit (≤ 100000); the export is itself audited (`audit_exported`). Returns the raw body. */
  auditExport: (format: "csv" | "json", f: AuditFilters, limit = 100000) => requestText(auditExportPath(format, f, limit)),
  auditVerify: () => request<AuditVerify>("GET", "/v1/tenant/audit/verify"),

  // ---- admin console ----
  setup: () => request<SetupReport>("GET", "/v1/tenant/setup"),
  models: () => request<ModelsReport>("GET", "/v1/tenant/models"),
  runDoctor: (model: string) => request<DoctorRun>("POST", "/v1/tenant/models/doctor", { model, save: true }),
  accessConnectors: () => request<AccessConnectorsReport>("GET", "/v1/tenant/access/connectors"),
  coverage: () => request<CoverageReport>("GET", "/v1/tenant/coverage"),
  accessDocuments: async (q: string, signal?: AbortSignal) =>
    unwrap<AccessDocument>(await request<unknown>("GET", `/v1/tenant/access/documents${qs({ q, limit: 20 })}`, undefined, { signal }), "items"),
  accessPrincipals: async (q: string, kind?: "user" | "group", signal?: AbortSignal) =>
    unwrap<AccessPrincipal>(await request<unknown>("GET", `/v1/tenant/access/principals${qs({ q, kind, limit: 20 })}`, undefined, { signal }), "items"),
  accessExplain: (user: string, docId: string) =>
    request<AccessExplain>("GET", `/v1/tenant/access/explain${qs({ user, doc_id: docId })}`),
  accessAudience: (docId: string, offset = 0, limit = 50) =>
    request<Audience>("GET", `/v1/tenant/access/audience${qs({ doc_id: docId, limit, offset })}`),
  overshared: (q: OversharedQuery) =>
    request<OversharedReport>(
      "GET",
      `/v1/tenant/access/overshared${qs({ limit: q.limit ?? 50, offset: q.offset ?? 0, connector_id: q.connector_id, min_ratio: q.min_ratio, sensitive_only: q.sensitive_only ? "true" : undefined })}`,
    ),
  probes: () => request<ProbeList>("GET", "/v1/tenant/access/probes"),
  addProbe: (v: { user: string; doc_id: string; expect: "allow" | "deny"; note?: string }) =>
    request<AccessProbe>("POST", "/v1/tenant/access/probes", v),
  runProbes: () => request<ProbeList>("POST", "/v1/tenant/access/probes/run"),
  deleteProbe: (id: string) => request<void>("DELETE", `/v1/tenant/access/probes/${encodeURIComponent(id)}`),

  erasureRequests: async (f: { state?: string; kind?: string; limit?: number } = {}) =>
    unwrap<ErasureRequest>(await request<unknown>("GET", `/v1/tenant/erasure-requests${qs({ ...f, limit: f.limit ?? 200 })}`), "items"),
  erasureRequest: (id: string) => request<ErasureRequest>("GET", `/v1/tenant/erasure-requests/${encodeURIComponent(id)}`),
  eraseDocument: (docId: string) => request<ErasureRequest>("POST", "/v1/tenant/erasure-requests/documents", { doc_id: docId }),
  eraseUser: (userId: string) => request<ErasureRequest>("POST", "/v1/tenant/erasure-requests/users", { user_id: userId }),
  verifyErasure: (id: string, subjectId?: string) =>
    request<ErasureVerify>("POST", `/v1/tenant/erasure-requests/${encodeURIComponent(id)}/verify`, subjectId ? { subject_id: subjectId } : {}),
  tombstones: async () => unwrap<Tombstone>(await request<unknown>("GET", "/v1/tenant/erasure-tombstones"), "items"),
  liftTombstone: (connectorId: string, sourceId: string) =>
    request<void>("DELETE", "/v1/tenant/erasure-tombstones", { connector_id: connectorId, source_id: sourceId }),
  retention: () => request<RetentionReport>("GET", "/v1/tenant/retention"),
  setRetention: (v: { kind: string; connector_id?: string | null; days: number | null }) => request<unknown>("PUT", "/v1/tenant/retention", v),
  clearRetention: (kind: string, connectorId?: string | null) =>
    request<void>("DELETE", `/v1/tenant/retention${qs({ kind, connector_id: connectorId ?? undefined })}`),

  scimTokens: async () => unwrap<ScimToken>(await request<unknown>("GET", "/v1/tenant/scim-tokens"), "tokens"),
  createScimToken: (v: { source: string; label?: string }) => request<ScimTokenCreated>("POST", "/v1/tenant/scim-tokens", v),
  revokeScimToken: (id: string) => request<void>("DELETE", `/v1/tenant/scim-tokens/${encodeURIComponent(id)}`),

  /** API keys of another member (admin). */
  memberKeys: async (userId: string) => unwrap<ApiKeyRow>(await request<unknown>("GET", `/v1/keys${qs({ user_id: userId })}`), "keys"),
  createMemberKey: (userId: string, label?: string) =>
    request<CreatedKey>("POST", `/v1/keys${qs({ user_id: userId })}`, label ? { label, user_id: userId } : { user_id: userId }),
  revokeMemberKey: (userId: string, keyId: string) => request<void>("DELETE", `/v1/keys/${encodeURIComponent(keyId)}${qs({ user_id: userId })}`),

  listServiceAccounts: async () =>
    unwrap<Record<string, unknown>>(await request<unknown>("GET", "/v1/tenant/service-accounts"), "service_accounts").map(normaliseServiceAccount),
  createServiceAccount: (v: ServiceAccountCreate) =>
    request<{ user_id: string; api_key: string }>("POST", "/v1/tenant/service-accounts", v),
  patchServiceAccount: (id: string, v: ServiceAccountPatch) =>
    request<unknown>("PATCH", `/v1/tenant/service-accounts/${id}`, v),
  deleteServiceAccount: (id: string) => request<void>("DELETE", `/v1/tenant/service-accounts/${id}`),
  /** Assumed: mints another key for the account (rotation step 1). */
  createServiceAccountKey: (id: string, scopes?: string[]) =>
    request<CreatedKey>("POST", `/v1/tenant/service-accounts/${id}/keys`, scopes ? { scopes } : {}),
  /** Keys come embedded in the service-account list item. */
  listServiceAccountKeys: async (id: string) => {
    const all = unwrap<Record<string, unknown>>(await request<unknown>("GET", "/v1/tenant/service-accounts"), "service_accounts");
    const sa = all.find((x) => (x.id ?? x.user_id) === id);
    return (Array.isArray(sa?.keys) ? sa.keys : []) as ApiKeyRow[];
  },
  /** Assumed: revokes one key (rotation step 2). */
  revokeServiceAccountKey: (id: string, keyId: string) =>
    request<void>("DELETE", `/v1/keys/${keyId}?user_id=${encodeURIComponent(id)}`),

  budget: async () => normaliseBudget(await request<unknown>("GET", "/v1/budget")),

  listConnectors: async (): Promise<ConnectorList> => {
    const raw = await request<unknown>("GET", "/v1/connectors");
    if (Array.isArray(raw)) return { connectors: raw as Connector[] };
    const o = (raw ?? {}) as Partial<ConnectorList> & { files?: { default_dir?: string | null } };
    return { connectors: o.connectors ?? [], default_files_root: o.default_files_root ?? o.files?.default_dir ?? null };
  },
  createConnector: (v: ConnectorCreate) => request<Connector>("POST", "/v1/connectors", v),
  patchConnector: (id: string, v: ConnectorPatch) => request<Connector>("PATCH", `/v1/connectors/${id}`, v),
  deleteConnector: (id: string) => request<void>("DELETE", `/v1/connectors/${id}`),
  syncConnector: (id: string) => request<{ workflow_id: string; connector_id: string }>("POST", `/v1/connectors/${id}/sync`),
  // ---- connect framework ----
  connectorKinds: async (): Promise<ConnectorManifest[]> => {
    const raw = await request<unknown>("GET", "/v1/connectors/kinds");
    if (Array.isArray(raw)) return raw as ConnectorManifest[];
    const o = (raw ?? {}) as { kinds?: ConnectorManifest[] | Record<string, ConnectorManifest>; manifests?: ConnectorManifest[] };
    const list = o.kinds ?? o.manifests ?? [];
    return Array.isArray(list) ? list : Object.values(list);
  },
  diagnoseDraft: (v: DiagnoseRequest) => request<DiagnoseResult>("POST", "/v1/connectors/diagnose", v),
  diagnoseConnector: (id: string) => request<DiagnoseResult>("POST", `/v1/connectors/${id}/diagnose`),
  oauthStart: (v: OAuthStart) => request<{ authorize_url: string }>("POST", "/v1/connectors/oauth/start", v),
  createHandoff: (v: HandoffCreate) => request<HandoffCreated>("POST", "/v1/connectors/handoffs", v),
  listHandoffs: async (): Promise<HandoffRow[]> => unwrap<HandoffRow>(await request<unknown>("GET", "/v1/connectors/handoffs"), "handoffs"),
  getHandoff: (token: string) => request<HandoffPublic>("GET", `/v1/handoffs/${encodeURIComponent(token)}`, undefined, { anonymous: true }),
  completeHandoff: (token: string, note?: string) =>
    request<HandoffPublic>("POST", `/v1/handoffs/${encodeURIComponent(token)}/complete`, note ? { note } : {}, { anonymous: true }),
  connectorRuns: async (id: string) =>
    unwrap<ConnectorRun>(await request<unknown>("GET", `/v1/connectors/${id}/runs`), "runs"),

  connectorDetails: (id: string) => request<ConnectorDetails>("GET", `/v1/connectors/${encodeURIComponent(id)}/details`),

  search: (req: SearchRequest) => request<SearchResponse>("POST", "/v1/search", req),

  createSession: (title?: string) => request<ChatSession>("POST", "/v1/chat/sessions", title ? { title } : {}),
  /** The caller's own sessions, newest first. */
  listChatSessions: (cursor?: string | null) =>
    request<SessionPage>("GET", `/v1/chat/sessions?limit=30${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`),
  renameChatSession: (id: string, title: string) => request<{ id: string; title: string }>("PATCH", `/v1/chat/sessions/${id}`, { title }),
  deleteChatSession: (id: string) => request<void>("DELETE", `/v1/chat/sessions/${id}`),
  getDocument: (id: string) => request<DocumentView>("GET", `/v1/documents/${encodeURIComponent(id)}`),
  onboarding: () => request<Onboarding>("GET", "/v1/tenant/onboarding"),
  dismissOnboarding: () => request<void>("POST", "/v1/tenant/onboarding/dismiss"),
  getSession: async (id: string) => normaliseSession(await request<RawSession>("GET", `/v1/chat/sessions/${id}`)),
  /** Ask in an existing session. The 202 carries the instant sources and the chosen path. */
  sendMessage: async (sessionId: string, message: string, tier: Tier, mode: ChatMode = "auto") =>
    normaliseSend(await request<SendResult>("POST", `/v1/chat/sessions/${sessionId}/messages`, { message, tier, mode }), sessionId),
  /** Ask, creating the session when `sessionId` is null (one round trip for a new conversation). */
  sendFirstMessage: async (v: { message: string; tier: Tier; mode?: ChatMode; sessionId: string | null }) =>
    normaliseSend(
      await request<SendResult>("POST", "/v1/chat/messages", { message: v.message, tier: v.tier, mode: v.mode ?? "auto", session_id: v.sessionId }),
      v.sessionId,
    ),
  /** Autocomplete for the question boxes; an empty `q` returns recent questions. */
  suggest: (q: string, signal?: AbortSignal, limit = 8) =>
    request<SuggestResponse>("GET", `/v1/suggest?q=${encodeURIComponent(q)}&limit=${limit}`, undefined, { signal }),

  research: (input: string, output_schema: object, tier: Tier) =>
    request<{ run_id: string }>("POST", "/v1/research", { input, output_schema, tier }),
  getRun: async (id: string) => {
    const r = await request<Run>("GET", `/v1/runs/${id}`);
    return { ...r, basis: normaliseBasis(r.basis), error: normaliseRunError(r.error) };
  },
  cancelRun: (id: string) => request<unknown>("POST", `/v1/runs/${id}/cancel`),

  listMonitors: async () => unwrap<Monitor>(await request<unknown>("GET", "/v1/monitors"), "monitors"),
  createMonitor: (query: string, webhook_url: string | null) =>
    request<Monitor>("POST", "/v1/monitors", { query, webhook_url }),
  deleteMonitor: (id: string) => request<void>("DELETE", `/v1/monitors/${id}`),
  monitorNotifications: (limit = 50) => request<MonitorNotifications>("GET", `/v1/monitors/notifications?limit=${limit}`),
  markMonitorsSeen: () => request<void>("POST", "/v1/monitors/notifications/seen"),
  monitorEvents: async (id: string) =>
    unwrap<MonitorEvent>(await request<unknown>("GET", `/v1/monitors/${id}/events`), "events"),

  /** Follow `GET /v1/runs/{id}/events` with resume + dedupe (see lib/sse.ts). */
  followRun: (
    id: string,
    onEvent: (e: RunEvent) => void,
    signal: AbortSignal,
    onConnection?: (state: "open" | "reconnecting", attempt: number) => void,
    afterSeq?: number,
  ) =>
    followRunEvents({
      url: `${API_URL}/v1/runs/${id}/events`,
      credentials: CREDENTIALS,
      fetchImpl,
      onEvent,
      onConnection,
      signal,
      afterSeq,
      // the stream can end without a terminal event (run marked failed out of band): ask the run itself
      checkStatus: async () => terminalEventsFor(await api.getRun(id)),
    }),
};
