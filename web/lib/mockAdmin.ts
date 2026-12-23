// In-browser mock of the admin console endpoints. mock.ts calls adminRoute() and
// passes what it owns (tenancy users, connectors, the audit list) through a context object, so this file
// never imports mock.ts. State lives in module-level variables and persists for the page session.

import { can, type Permission } from "./admin";
import type {
  AccessConnectorsReport,
  AccessDocument,
  AccessProbe,
  AccessPrincipal,
  AclEntry,
  AccessPath,
  Audience,
  AudienceGrant,
  CoverageReport,
  DirectorySource,
  DoctorResult,
  ErasureReceipt,
  ErasureRequest,
  ModelInfo,
  ModelRoute,
  ModelsReport,
  OverReasonKind,
  OversharedItem,
  OversharedReport,
  PathHop,
  RetentionPolicy,
  ScimToken,
  SetupReport,
  Tombstone,
} from "./admin-types";
import type { Role } from "./types";

// ---------- context from mock.ts ----------

export interface AuditMockRow {
  id: string;
  at: string;
  user_id: string | null;
  user_email: string | null;
  actor_label?: string | null;
  actor_kind: string;
  action: string;
  query: string | null;
  run_id: string | null;
  docs: { doc_id: string; title: string | null }[];
  denied_count: number;
  key_id?: string | null;
  request_id?: string | null;
  seq?: number | null;
  target_type?: string | null;
  target_id?: string | null;
  details?: Record<string, unknown> | null;
  redacted_at?: string | null;
  entry_hash?: string | null;
}

export interface AdminCtx {
  bearer: string;
  signal?: AbortSignal | null;
  /** Workspace members (the tenancy list in mock.ts). */
  users: () => { id: string; email: string; display_name: string | null; role: string; groups: string[] }[];
  /** Connectors known to the mock (id, name, kind, status). */
  connectors: () => { id: string; name: string; kind: string; status?: string; paused?: boolean }[];
  /** The mock audit list after the since/until/user/doc/action/actor filters. */
  auditFiltered: (url: URL, empty: boolean) => AuditMockRow[];
}

// ---------- small helpers ----------

const json = (body: unknown, status = 200) =>
  new Response(body === undefined ? null : JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const err = (status: number, code: string, message: string) => json({ error: { code, message } }, status);
const noContent = () => new Response(null, { status: 204 });
const forbidden = () => err(403, "forbidden", "Your role cannot do this");
const ago = (h: number) => new Date(Date.now() - h * 3600_000).toISOString();
const ahead = (h: number) => ago(-h);
const uid = () =>
  typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Math.random().toString(16).slice(2)}-${Date.now().toString(16)}`;
const sleep = (ms: number, signal?: AbortSignal | null) =>
  new Promise<void>((resolve, reject) => {
    if (signal?.aborted) return reject(new DOMException("Aborted", "AbortError"));
    const t = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => {
      clearTimeout(t);
      reject(new DOMException("Aborted", "AbortError"));
    });
  });

/** A stable sha256-looking hex string for a seed (not a real hash). */
export function fakeHex(seed: string, len = 64): string {
  let h = 2166136261;
  let out = "";
  let i = 0;
  while (out.length < len) {
    h ^= (seed.charCodeAt(i % seed.length) || 7) + i;
    h = Math.imul(h, 16777619) >>> 0;
    out += h.toString(16).padStart(8, "0");
    i++;
  }
  return out.slice(0, len);
}
const randToken = (n: number) => Array.from({ length: n }, () => "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"[Math.floor(Math.random() * 62)]).join("");
const num = (v: string | null, d: number, max = 1000) => {
  const n = Number(v);
  return Number.isFinite(n) && v !== null && v !== "" ? Math.max(0, Math.min(max, Math.floor(n))) : d;
};

const ALICE_ID = "5b2f9a10-0000-4000-8000-0000000a11ce";
const ALICE = "alice@acme.test";

// ---------- the mock company: people, groups, documents ----------

interface Person {
  email: string;
  name: string | null;
  kind: "user" | "external";
  state: "active" | "inactive";
  groups: string[]; // group keys this person belongs to directly
}
const gk = (slug: string) => `group:${slug}@acme.test`;
const GROUPS: Record<string, { name: string; members: number }> = {
  [gk("finance")]: { name: "Finance", members: 6 },
  [gk("hr")]: { name: "HR", members: 4 },
  [gk("legal")]: { name: "Legal", members: 3 },
  [gk("all")]: { name: "Everyone", members: 40 },
  [gk("contractors")]: { name: "Contractors", members: 3 },
  [gk("emea")]: { name: "EMEA", members: 2 },
  [gk("sales")]: { name: "Sales", members: 28 },
  [gk("security")]: { name: "Security", members: 2 },
};
/** Group-in-group membership: EMEA is a member of Finance; contractors are (by mistake) members of Everyone. */
const GROUP_PARENTS: Record<string, string[]> = { [gk("emea")]: [gk("finance")], [gk("contractors")]: [gk("all")] };

const PEOPLE: Person[] = [
  { email: ALICE, name: "Alice", kind: "user", state: "active", groups: [gk("legal"), gk("all")] },
  { email: "ann@acme.test", name: "Ann", kind: "user", state: "active", groups: [gk("emea"), gk("all")] },
  { email: "bob@acme.test", name: "Bob", kind: "user", state: "active", groups: [gk("finance"), gk("all")] },
  { email: "carol@acme.test", name: "Carol", kind: "user", state: "active", groups: [gk("hr"), gk("all")] },
  { email: "dave@acme.test", name: "Dave", kind: "user", state: "active", groups: [gk("security"), gk("all")] },
  { email: "erin@acme.test", name: "Erin", kind: "user", state: "active", groups: [gk("all")] },
  { email: "frank@contractor.test", name: "Frank", kind: "external", state: "active", groups: [gk("contractors")] },
  { email: "former.employee@acme.test", name: null, kind: "user", state: "inactive", groups: [] },
  ...Array.from({ length: 34 }, (_, i) => ({
    email: `user${String(i + 1).padStart(2, "0")}@acme.test`,
    name: null,
    kind: "user" as const,
    state: "active" as const,
    groups: i < 28 ? [gk("sales"), gk("all")] : [gk("all")],
  })),
];
const POPULATION = PEOPLE.filter((x) => x.kind === "user" && x.state === "active"); // 40 workspace users
const userKey = (x: Person) => `user:${x.email}`;
const findPerson = (input: string): Person | undefined => {
  const v = input.trim().toLowerCase().replace(/^user:/, "");
  return (
    PEOPLE.find((x) => x.email === v) ??
    PEOPLE.find((x) => x.email.split("@")[0] === v) ??
    PEOPLE.find((x) => x.name?.toLowerCase() === v)
  );
};

type ConnSlot = "files" | "drive" | "sp";
const SLOTS: Record<ConnSlot, { id: string; legacy: string; name: string; kind: string; documents: number }> = {
  files: { id: "c0a1f100-0000-4000-8000-00000000f11e", legacy: "conn-files", name: "Team docs", kind: "files", documents: 120 },
  drive: { id: "c0a1f100-0000-4000-8000-0000000d41fe", legacy: "conn-drive", name: "Finance drive", kind: "gdrive", documents: 76 },
  sp: { id: "c0a1f100-0000-4000-8000-00000005b017", legacy: "conn-sharepoint", name: "Legal SharePoint", kind: "sharepoint", documents: 40 },
};
const slotInfo = (slot: ConnSlot, ctx?: AdminCtx) => {
  const base = SLOTS[slot];
  const live = ctx?.connectors().find((c) => c.id === base.legacy);
  return { ...base, name: live?.name ?? base.name, kind: live?.kind ?? base.kind, status: live?.status ?? "active", paused: live?.paused ?? false };
};

interface AclSpec {
  effect: "allow" | "deny";
  key: string;
}
interface WorldDoc {
  id: string;
  title: string;
  uri: string;
  slot: ConnSlot;
  doc_type: string | null;
  acl: AclSpec[];
}
const A = (key: string): AclSpec => ({ effect: "allow", key });
const D = (key: string): AclSpec => ({ effect: "deny", key });
const drive = (id: string) => `https://drive.google.com/file/d/${id}/view`;
const sp = (path: string) => `https://acme.sharepoint.com/sites/legal/Shared%20Documents/${path}`;
const ALL = gk("all");

const MSA_ID = "sp:legal-globex-msa-2025";
const SALARY_ID = "gdrive:1SalaryBands2026";
const Q3_ID = "files:finance/q3-report";
const REVIEWS_ID = "files:hr/performance-reviews-2026";
const VENDOR_ID = "gdrive:1VendorPricingReview";

const WORLD: WorldDoc[] = [
  { id: Q3_ID, title: "Q3 financial report", uri: "file:///srv/share/finance/q3.xlsx", slot: "files", doc_type: null, acl: [A(gk("finance"))] },
  { id: SALARY_ID, title: "Salary bands 2026", uri: drive("1SalaryBands2026"), slot: "drive", doc_type: "policy", acl: [A(ALL), A(gk("hr"))] },
  { id: "files:hr/employee-handbook", title: "Employee handbook", uri: "file:///srv/share/hr/handbook.pdf", slot: "files", doc_type: "policy", acl: [A(ALL)] },
  { id: REVIEWS_ID, title: "Performance reviews 2026", uri: "file:///srv/share/hr/reviews-2026.xlsx", slot: "files", doc_type: null, acl: [A(gk("hr"))] },
  { id: MSA_ID, title: "Acme–Globex MSA 2025", uri: sp("Globex-MSA-2025.pdf"), slot: "sp", doc_type: "contract", acl: [A(gk("legal")), A("public")] },
  { id: "sp:legal-nda-template", title: "NDA template", uri: sp("NDA-template.docx"), slot: "sp", doc_type: "contract", acl: [A(gk("legal")), { effect: "allow", key: "group:legal-external@acme.test" }] },
  { id: VENDOR_ID, title: "Vendor pricing review", uri: drive("1VendorPricingReview"), slot: "drive", doc_type: null, acl: [A(ALL), D(gk("contractors"))] },
  { id: "gdrive:1BrandGuidelines", title: "Brand guidelines", uri: drive("1BrandGuidelines"), slot: "drive", doc_type: null, acl: [A("link:org")] },
  { id: "gdrive:1PricingSheet", title: "Pricing sheet 2027", uri: drive("1PricingSheet"), slot: "drive", doc_type: null, acl: [A("domain:acme.test")] },
  { id: "gdrive:1AllHandsQ3", title: "All-hands deck Q3", uri: drive("1AllHandsQ3"), slot: "drive", doc_type: null, acl: [A(ALL)] },
  { id: "gdrive:1CustomerRefs", title: "Customer references", uri: drive("1CustomerRefs"), slot: "drive", doc_type: null, acl: [A(gk("sales"))] },
  { id: "gdrive:1SalesPlaybook", title: "Sales playbook", uri: drive("1SalesPlaybook"), slot: "drive", doc_type: null, acl: [A(gk("sales")), A(gk("finance"))] },
  { id: "gdrive:1Q4Forecast", title: "Q4 revenue forecast", uri: drive("1Q4Forecast"), slot: "drive", doc_type: null, acl: [A(ALL)] },
  { id: "gdrive:1OfficeMove", title: "Office move FAQ", uri: drive("1OfficeMove"), slot: "drive", doc_type: null, acl: [A("domain:acme.test")] },
  { id: "files:org-chart", title: "Org chart", uri: "file:///srv/share/hr/org-chart.pdf", slot: "files", doc_type: null, acl: [A(ALL)] },
  { id: "files:expense-policy", title: "Expense policy", uri: "file:///srv/share/finance/expense-policy.pdf", slot: "files", doc_type: "policy", acl: [A(ALL)] },
  { id: "files:travel-policy", title: "Travel policy", uri: "file:///srv/share/finance/travel-policy.pdf", slot: "files", doc_type: "policy", acl: [A(ALL)] },
  { id: "files:security-incident-postmortem", title: "Security incident postmortem", uri: "file:///srv/share/security/postmortem-0912.pdf", slot: "files", doc_type: null, acl: [A(ALL)] },
  { id: "files:roadmap-2027", title: "Product roadmap 2027", uri: "file:///srv/share/product/roadmap-2027.pdf", slot: "files", doc_type: null, acl: [A(ALL)] },
  { id: "files:onboarding-checklist", title: "Customer onboarding checklist", uri: "file:///srv/share/cs/onboarding.pdf", slot: "files", doc_type: null, acl: [A(ALL)] },
  { id: "sp:partner-agreement-draft", title: "Partner agreement draft", uri: sp("Partner-agreement-draft.docx"), slot: "sp", doc_type: "contract", acl: [A("domain:acme.test")] },
  { id: "sp:board-minutes-nov", title: "Board minutes November", uri: sp("Board-minutes-Nov.pdf"), slot: "sp", doc_type: null, acl: [A(gk("legal")), A("group:board@acme.test")] },
  { id: "files:eng-runbook", title: "Engineering runbook", uri: "file:///srv/share/eng/runbook.md", slot: "files", doc_type: null, acl: [A(gk("security"))] },
  { id: "files:legal-hold-list", title: "Legal hold list", uri: "file:///srv/share/legal/holds.xlsx", slot: "files", doc_type: null, acl: [A(gk("legal"))] },
  { id: "gdrive:1ArchivedExport", title: "Archived export (no permissions recorded)", uri: drive("1ArchivedExport"), slot: "drive", doc_type: null, acl: [] },
];
const findDoc = (id: string | null) => (id ? WORLD.find((d) => d.id === id) : undefined);

function entryMeta(key: string): { kind: string; name: string | null; resolved: boolean; broad: string | null } {
  if (key === "public") return { kind: "public", name: "Anyone (public)", resolved: true, broad: "public" };
  if (key.startsWith("domain:")) return { kind: "domain", name: `Everyone at ${key.slice(7)}`, resolved: true, broad: "domain" };
  if (key.startsWith("link:")) return { kind: "link", name: "Anyone in the organisation with the link", resolved: true, broad: "link" };
  if (key.startsWith("group:")) {
    const g = GROUPS[key];
    const broad = key === ALL ? "everyone" : g && g.members >= 25 ? "large_group" : null;
    return { kind: "group", name: g?.name ?? null, resolved: !!g, broad };
  }
  const p = findPerson(key);
  return { kind: p?.kind ?? "user", name: p?.name ?? null, resolved: !!p, broad: null };
}

const memberOf = (key: string): string[] => (key.startsWith("user:") ? findPerson(key)?.groups ?? [] : GROUP_PARENTS[key] ?? []);
/** Every group a principal reaches, with the shortest chain of keys from the principal up to it. */
function closure(key: string): Map<string, string[]> {
  const out = new Map<string, string[]>();
  const queue: string[][] = [[key]];
  while (queue.length) {
    const chain = queue.shift()!;
    for (const g of memberOf(chain[chain.length - 1])) {
      if (out.has(g)) continue;
      const next = [...chain, g];
      out.set(g, next);
      queue.push(next);
    }
  }
  return out;
}
function hop(key: string): PathHop {
  if (key.startsWith("user:")) {
    const p = findPerson(key);
    return { key, display_name: p?.name ?? null, kind: p?.kind ?? "user", source: null };
  }
  return { key, display_name: GROUPS[key]?.name ?? null, kind: "group", source: "entra" };
}
/** The path that makes `entry` apply to `person`, or null when it does not. */
function matchPath(person: Person, e: AclSpec): AccessPath | null {
  if (person.state !== "active") return null;
  const k = userKey(person);
  const base = { effect: e.effect, key: e.key };
  if (e.key === "public") return { ...base, via: [hop(k)], special: "public" };
  if (e.key.startsWith("domain:")) return person.email.endsWith(`@${e.key.slice(7)}`) ? { ...base, via: [hop(k)], special: "domain" } : null;
  if (e.key.startsWith("link:")) return person.email.endsWith("@acme.test") ? { ...base, via: [hop(k)], special: "domain" } : null;
  if (e.key === k) return { ...base, via: [hop(k)], special: null };
  const chain = closure(k).get(e.key);
  return chain ? { ...base, via: chain.map(hop), special: null } : null;
}
const visibleFor = (person: Person, doc: WorldDoc) =>
  person.state === "active" && !doc.acl.some((e) => e.effect === "deny" && matchPath(person, e)) && doc.acl.some((e) => e.effect === "allow" && matchPath(person, e));

const docRef = (d: WorldDoc, ctx?: AdminCtx): AccessDocument => ({
  doc_id: d.id,
  title: d.title,
  uri: d.uri,
  connector_id: SLOTS[d.slot].id,
  connector_name: slotInfo(d.slot, ctx).name,
  deleted: false,
  acl_set_id: d.acl.length ? 10 + WORLD.indexOf(d) : null,
});

// ---------- 10. setup ----------

function setupReport(): SetupReport {
  const steps: SetupReport["steps"] = [
    { id: "idp", title: "Connect your identity provider", status: "done", detail: "Single sign-on is configured with https://login.microsoftonline.com/acme-tenant/v2.0. Members sign in with their work account.", href: "/settings", optional: false },
    { id: "directory", title: "Sync your user directory", status: "done", detail: "Microsoft Entra ID syncs every 6 hours: 38 users, 12 groups, 85 memberships. Last sync completed 25 minutes ago.", href: "/admin/permissions", optional: false },
    { id: "source", title: "Connect a document source", status: "done", detail: "3 connectors are syncing 236 documents. The Finance drive failed its last sync (rate limit); it will retry.", href: "/connectors", optional: false },
    { id: "permissions", title: "Check that source permissions were understood", status: "warn", detail: "4 principals in permissions are unresolved. Documents shared with them are hidden from everyone until the directory knows them.", href: "/admin/permissions", optional: false },
    { id: "models", title: "Review which models answer questions", status: "done", detail: "Preset t1 is active. One local model (qwen3-32b) measured weaker than declared; see the routing table.", href: "/admin/models", optional: false },
    { id: "probes", title: "Add access probes for people who must not see something", status: "todo", detail: "Pick a person and a document that must stay hidden. The check re-runs whenever you press Run all, so a permission change that leaks shows up.", href: "/admin/access", optional: false },
    { id: "oversharing", title: "Review overshared documents", status: "warn", detail: "18 documents are visible to most of the company. Fix the sharing in the source system, then sync again.", href: "/admin/oversharing", optional: false },
    { id: "retention", title: "Set how long data is kept", status: "todo", detail: "Defaults apply today: runs 90 days, superseded versions 30 days. Set your own policy or a legal hold if you need one.", href: "/admin/erasure", optional: true },
    { id: "roles", title: "Give people the right roles", status: "done", detail: "1 admin, 1 security admin, 1 auditor and 3 members. Everyone else has no console access.", href: "/admin/members", optional: false },
    { id: "audit", title: "Look at the audit log", status: "todo", detail: "Open the log once to confirm it records searches, role changes and exports, and run Verify to check the chain.", href: "/admin/audit", optional: false },
  ];
  return { steps, done: steps.filter((s) => s.status !== "todo").length, total: steps.length };
}

// ---------- 1. models ----------

const STAGES = ["plan", "read", "answer", "extract", "judge", "quick"];
const TIERS = ["lite", "base", "core", "pro"];
const MIN_TIER: Record<string, string> = { plan: "T2", read: "T3", answer: "T2", extract: "T3", judge: "T2", quick: "T3" };
const ROUTE_TABLE: Record<string, string[]> = {
  // stage -> model for lite, base, core, pro
  plan: ["qwen3-32b", "claude-sonnet-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
  read: ["claude-haiku-4-5", "claude-haiku-4-5", "claude-sonnet-5-5", "claude-sonnet-5-5"],
  answer: ["claude-haiku-4-5", "claude-sonnet-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
  extract: ["qwen3-32b", "claude-haiku-4-5", "claude-sonnet-5-5", "claude-sonnet-5-5"],
  judge: ["qwen3-32b", "claude-sonnet-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
  quick: ["claude-haiku-4-5", "claude-haiku-4-5", "claude-haiku-4-5", "claude-haiku-4-5"],
};
const tierRank = (t: string | null | undefined) => (t === "T1" ? 1 : t === "T2" ? 2 : t === "T3" ? 3 : 4);

interface StoredModel {
  name: string;
  endpoint: string;
  provider: string;
  local: boolean;
  model_class: string;
  declared_tier: string;
  context_tokens: number;
  priced: boolean;
  doctor: DoctorResult | null;
}
const QWEN_PROBES = { text: true, tool_round_trip: true, parallel_tools: false, agent_tool_call: true, structured: true };
const models: StoredModel[] = [
  { name: "claude-opus-5-5", endpoint: "anthropic", provider: "anthropic", local: false, model_class: "frontier", declared_tier: "T1", context_tokens: 200000, priced: true, doctor: null },
  { name: "claude-sonnet-5-5", endpoint: "anthropic", provider: "anthropic", local: false, model_class: "frontier", declared_tier: "T1", context_tokens: 200000, priced: true, doctor: null },
  { name: "claude-haiku-4-5", endpoint: "anthropic", provider: "anthropic", local: false, model_class: "small", declared_tier: "T2", context_tokens: 200000, priced: true, doctor: null },
  {
    name: "qwen3-32b",
    endpoint: "vllm-local",
    provider: "openai-compatible",
    local: true,
    model_class: "open-weights",
    declared_tier: "T2",
    context_tokens: 32768,
    priced: false,
    doctor: {
      tier: "T3",
      declared_tier: "T2",
      at: ago(30),
      structured_mode: "json_object",
      parallel_tools: false,
      context_tokens: 32768,
      probes: QWEN_PROBES,
      reasons: ["parallel tool calls came back sequentially", "structured output needed a retry on 2 of 5 samples", "tool arguments were truncated above 24k tokens of context"],
    },
  },
  { name: "llama-offline-70b", endpoint: "vllm-local", provider: "openai-compatible", local: true, model_class: "open-weights", declared_tier: "T2", context_tokens: 131072, priced: false, doctor: null },
];
let doctorRunning: string | null = null;
const effTier = (m: StoredModel) => m.doctor?.tier ?? m.declared_tier;

function modelsReport(): ModelsReport {
  const byName = new Map(models.map((m) => [m.name, m]));
  const problems: string[] = [];
  const routes: ModelRoute[] = [];
  const usedBy = new Map<string, string[]>();
  for (const stage of STAGES)
    TIERS.forEach((tier, i) => {
      const m = byName.get(ROUTE_TABLE[stage][i])!;
      const mt = effTier(m);
      const ok = tierRank(mt) <= tierRank(MIN_TIER[stage]);
      if (!ok) problems.push(`stage ${stage} at tier ${tier} -> ${m.name}: model tier ${mt} is below ${MIN_TIER[stage]} for this stage`);
      usedBy.set(m.name, [...(usedBy.get(m.name) ?? []), `${stage}/${tier}`]);
      routes.push({
        stage,
        tier,
        model: m.name,
        max_tokens: stage === "quick" ? 2000 : 16000,
        effort: tier === "lite" ? "low" : null,
        endpoint: m.endpoint,
        model_tier: mt,
        min_tier: MIN_TIER[stage],
        local: m.local,
        priced: m.priced,
        ok,
      });
    });
  const infos: ModelInfo[] = models.map((m) => ({
    name: m.name,
    endpoint: m.endpoint,
    provider: m.provider,
    local: m.local,
    model_class: m.model_class,
    declared_tier: m.declared_tier,
    effective_tier: effTier(m),
    context_tokens: m.context_tokens,
    priced: m.priced,
    used_by: usedBy.get(m.name) ?? [],
    doctor: m.doctor,
    below_declared: !!m.doctor && tierRank(m.doctor.tier) > tierRank(m.declared_tier),
  }));
  return {
    preset: "t1",
    local_models_only: false,
    pinned: null,
    problems,
    stages: STAGES,
    tiers: TIERS,
    routes,
    models: infos,
    endpoints: [
      { name: "anthropic", provider: "anthropic", platform: "api", local: false, host: null, residency: null },
      { name: "vllm-local", provider: "openai-compatible", platform: "vllm", local: true, host: "llm.internal:8000", residency: "eu" },
    ],
    doctor: { enabled: true, results_file: true, running: doctorRunning },
  };
}

async function runDoctor(body: Record<string, unknown>, signal?: AbortSignal | null): Promise<Response> {
  const name = String(body.model ?? "");
  const m = models.find((x) => x.name === name);
  if (!m) return err(400, "unknown_model", `Unknown model "${name}"`);
  if (doctorRunning) return err(409, "doctor_running", `The doctor is already testing ${doctorRunning}; one run at a time`);
  doctorRunning = m.name;
  try {
    if (m.name.includes("offline")) {
      await sleep(600, signal);
      return err(502, "doctor_failed", `Could not reach endpoint "${m.endpoint}" (llm.internal:8000): connection refused`);
    }
    await sleep(2500, signal);
    const weak = m.name === "qwen3-32b";
    const result: DoctorResult & { model: string; endpoint: string; calls: number } = {
      model: m.name,
      endpoint: m.endpoint,
      declared_tier: m.declared_tier,
      tier: weak ? "T3" : m.declared_tier,
      reasons: weak ? m.doctor?.reasons ?? ["parallel tool calls came back sequentially"] : [],
      structured_mode: weak ? "json_object" : "strict_schema",
      parallel_tools: !weak,
      context_tokens: m.context_tokens,
      probes: weak ? QWEN_PROBES : { text: true, tool_round_trip: true, parallel_tools: true, agent_tool_call: true, structured: true },
      calls: 6,
      at: new Date().toISOString(),
    };
    const save = body.save !== false;
    if (save) {
      const { model: _m, endpoint: _e, calls: _c, ...stored } = result;
      void _m;
      void _e;
      void _c;
      m.doctor = stored;
    }
    return json({ result, saved: save });
  } finally {
    doctorRunning = null;
  }
}

// ---------- 2. connector permission status, directory ----------

const directorySources = (): DirectorySource[] =>
  [
    {
      source: "entra",
      schedule_cron: "0 */6 * * *",
      paused: false,
      created_at: ago(24 * 20),
      updated_at: ago(24 * 3),
      next_fire_at: ahead(5.5),
      last_fired_at: ago(0.45),
      runs: [
        { id: "dr-0003", task_id: "dt-1", dry_run: false, status: "completed", stats: { users: 38, groups: 12, memberships: 85 }, errors: [], started_at: ago(0.45), finished_at: ago(0.43) },
        { id: "dr-0002", task_id: "dt-1", dry_run: false, status: "completed", stats: { users: 38, groups: 12, memberships: 84 }, errors: [], started_at: ago(6.45), finished_at: ago(6.42) },
        { id: "dr-0001", task_id: "dt-1", dry_run: true, status: "failed", stats: {}, errors: ["Graph API 429: throttled; retry after 30 s"], started_at: ago(24 * 20), finished_at: ago(24 * 20 - 0.01) },
      ],
    },
  ] as unknown as DirectorySource[];

function flaggedByConnector(): Record<string, number> {
  const out: Record<string, number> = {};
  for (const it of oversharedAll()) out[it.connector_id ?? ""] = (out[it.connector_id ?? ""] ?? 0) + 1;
  return out;
}

function connectorsReport(ctx: AdminCtx): AccessConnectorsReport {
  const flagged = flaggedByConnector();
  const row = (slot: ConnSlot, o: Record<string, unknown>) => {
    const c = slotInfo(slot, ctx);
    return {
      id: c.id,
      name: c.name,
      kind: c.kind,
      status: c.status,
      paused: c.paused,
      documents: c.documents,
      broad_documents: (flagged[c.id] ?? 0) * 4,
      ...o,
    };
  };
  const connectors = [
    row("files", { documents_without_acl: 0, principals_referenced: 18, principals_resolved: 18, principals_unresolved: 0, last_acl_sync_at: ago(0.1), last_sync_status: "completed", last_sync_error: null, skipped_total: 3, skip_reasons: { too_large: 2, unsupported: 1 } }),
    row("drive", { documents_without_acl: 3, principals_referenced: 24, principals_resolved: 22, principals_unresolved: 2, last_acl_sync_at: ago(9), last_sync_status: "failed", last_sync_error: "Drive API 403: rate limit exceeded", skipped_total: 4, skip_reasons: { no_text: 1, too_large: 1, unsupported: 1, export_refused: 1 } }),
    row("sp", { documents_without_acl: 0, principals_referenced: 14, principals_resolved: 12, principals_unresolved: 2, last_acl_sync_at: ago(2), last_sync_status: "completed", last_sync_error: null, skipped_total: 0, skip_reasons: {} }),
  ] as AccessConnectorsReport["connectors"];
  const ref = (slot: ConnSlot) => ({ id: SLOTS[slot].id, name: slotInfo(slot, ctx).name });
  return {
    connectors,
    unresolved: [
      { key: "group:finance-contractors@acme.test", effect: "allow", documents: 12, connectors: [ref("drive")] },
      { key: "group:legal-external@acme.test", effect: "allow", documents: 5, connectors: [ref("sp")] },
      { key: "user:old.employee@acme.test", effect: "deny", documents: 3, connectors: [ref("drive")] },
      { key: "group:board@acme.test", effect: "allow", documents: 2, connectors: [ref("sp")] },
    ],
    unresolved_total: 4,
    identity: { users: 40, groups: 12, external: 3, memberships: 85, epoch: 17 },
    directory: directorySources(),
  };
}

// ---------- 3. coverage ----------

function coverageReport(ctx: AdminCtx): CoverageReport {
  const t = (doc_type: string, ok: number, pending: number, failed: number, skipped: number, unclassified: number, missing: number, stale: number) => ({
    doc_type,
    documents: ok + pending + failed + skipped + unclassified + missing,
    ok,
    pending,
    failed,
    skipped,
    unclassified,
    missing,
    stale,
  });
  const types = [
    t("invoice", 48, 1, 0, 0, 0, 3, 1),
    t("purchase_order", 16, 0, 0, 0, 0, 2, 0),
    t("contract", 25, 2, 1, 0, 1, 2, 2),
    t("security_assessment", 8, 0, 0, 1, 0, 0, 0),
    t("policy", 30, 1, 0, 1, 2, 0, 0),
    t("ticket", 37, 2, 0, 0, 0, 1, 3),
    t("other", 30, 0, 0, 3, 3, 0, 0),
    t("(none)", 0, 0, 0, 0, 0, 16, 0),
  ];
  const by: Record<ConnSlot, Record<string, number>> = {
    files: { invoice: 20, contract: 3, security_assessment: 9, policy: 26, ticket: 40, other: 22 },
    drive: { invoice: 32, purchase_order: 18, other: 10, "(none)": 16 },
    sp: { contract: 28, policy: 8, other: 4 },
  };
  const slots: ConnSlot[] = ["files", "drive", "sp"];
  return {
    documents: types.reduce((n, x) => n + x.documents, 0),
    connectors: slots.map((s) => {
      const c = slotInfo(s, ctx);
      return { id: c.id, name: c.name, kind: c.kind, documents: c.documents, by_type: by[s] };
    }),
    types,
    facts: { total: 900, verified: 850, unverified: 47, disputed: 3 },
    failed: [{ doc_id: MSA_ID, title: "Acme–Globex MSA 2025", doc_type: "contract", error: "model returned an invalid date for effective_date", updated_at: ago(5) }],
    unverified_samples: [
      { doc_id: "files:invoices/inv-2026-0412", title: "Invoice INV-2026-0412", field: "total_amount", reason: "the amount was not found in the source text" },
      { doc_id: "files:invoices/inv-2026-0455", title: "Invoice INV-2026-0455", field: "due_date", reason: "two different dates appear near the label" },
      { doc_id: "sp:partner-agreement-draft", title: "Partner agreement draft", field: "governing_law", reason: "the value is only in a scanned image" },
      { doc_id: "files:policies/data-retention", title: "Data retention policy", field: "owner", reason: "the quoted text does not contain the value" },
    ],
    index: { backend: "postgres", lexical: "bm25", writers: ["postgres"], reindex_pending: 2, stale: 0, last_indexed_at: ago(0.05), error: null } as CoverageReport["index"],
  };
}

// ---------- 4. audit ----------

export function adminAuditRows(users: { id: string; email: string; display_name: string | null }[]): AuditMockRow[] {
  const who = (email: string) => users.find((u) => u.email === email) ?? { id: null, email, display_name: null };
  const row = (n: number, hoursAgo: number, actor: string, action: string, target_type: string | null, target_id: string | null, details: Record<string, unknown> | null): AuditMockRow => {
    const u = who(actor);
    return {
      id: `aud-adm-${String(n).padStart(2, "0")}`,
      at: ago(hoursAgo),
      user_id: u.id,
      user_email: u.email,
      actor_label: u.display_name,
      actor_kind: "human",
      action,
      query: null,
      run_id: null,
      docs: [],
      denied_count: 0,
      request_id: `req-${fakeHex(`adm${n}`, 12)}`,
      target_type,
      target_id,
      details,
    };
  };
  const dave = users.find((u) => u.email === "dave@acme.test")?.id ?? "dave";
  return [
    row(1, 3, ALICE, "role_changed", "user", dave, { email: "dave@acme.test", from: "member", to: "security_admin" }),
    row(2, 30, ALICE, "erasure_requested", "erasure_request", ERASURE_IDS.running, { kind: "user", reason: "subject_request" }),
    row(3, 29, ALICE, "model_doctor_run", "model", "qwen3-32b", { tier: "T3", declared_tier: "T2", saved: true }),
    row(4, 52, ALICE, "retention_changed", "retention", "runs", { days: 180, connector_id: null }),
    row(5, 400, ALICE, "scim_token_created", "scim_token", SCIM_SEED_IDS.active, { source: "entra", label: "Entra provisioning" }),
    row(6, 6, "dave@acme.test", "access_explained", "document", SALARY_ID, { user: "frank@contractor.test", decision: "allowed" }),
    row(7, 7, "dave@acme.test", "overshare_report_viewed", null, null, { flagged: 18, sensitive_only: false }),
    row(8, 20, "erin@acme.test", "audit_exported", null, null, { format: "csv", rows: 57 }),
    row(9, 20.1, "erin@acme.test", "audit_verified", null, null, { ok: true }),
    row(10, 80, ALICE, "legal_hold_changed", "connector", SLOTS.sp.id, { enabled: true }),
    row(11, 8, "dave@acme.test", "access_probe_changed", "access_probe", "probe-1", { user: "frank@contractor.test", expect: "deny", action: "created" }),
    row(12, 5.5, "dave@acme.test", "access_probes_run", null, null, { passed: 2, failed: 1 }),
    row(13, 300, ALICE, "user_added", "user", "frank@contractor.test", { email: "frank@contractor.test", role: "member" }),
  ];
}
export const ADMIN_AUDIT_ROWS = 13;

function exportItem(r: AuditMockRow) {
  return {
    id: r.id,
    at: r.at,
    actor_user_id: r.user_id,
    actor_email: r.user_email,
    actor_label: r.actor_label ?? null,
    actor_kind: r.actor_kind,
    key_id: r.key_id ?? null,
    action: r.action,
    query: r.query,
    run_id: r.run_id,
    doc_ids: r.docs.map((d) => d.doc_id),
    documents: r.docs,
    denied_count: r.denied_count,
    request_id: r.request_id ?? null,
    seq: r.seq ?? null,
    target_type: r.target_type ?? null,
    target_id: r.target_id ?? null,
    details: r.details ?? null,
    redacted_at: r.redacted_at ?? null,
    entry_hash: r.entry_hash ?? null,
  };
}

// ---------- 5. erasure and retention ----------

const ERASURE_IDS = {
  running: "e5a50000-0000-4000-8000-000000000001",
  completed: "e5a50000-0000-4000-8000-000000000002",
  scheduled: "e5a50000-0000-4000-8000-000000000003",
  failed: "e5a50000-0000-4000-8000-000000000004",
};
const OLD_DOC_ID = "gdrive:1OldPricingSheet";

function seedErasures(): ErasureRequest[] {
  const base = {
    subject: null as Record<string, unknown> | null,
    requested_by: ALICE,
    started_at: null as string | null,
    completed_at: null as string | null,
    overdue: false,
    error: null as string | null,
    receipt: null as ErasureReceipt | null,
    receipt_digest: null as string | null,
  };
  const at = ago(99.5);
  const receipt: ErasureReceipt = {
    version: 1,
    request_id: ERASURE_IDS.completed,
    kind: "document",
    reason: "admin_request",
    subject_key: OLD_DOC_ID,
    requested_by: ALICE,
    requested_at: ago(100),
    due_at: ago(76),
    started_at: ago(99.8),
    completed_at: at,
    within_sla: true,
    stores: [
      { store: "postgres", kind: "sql", tables: ["documents", "chunks"], purged: 42, at, remaining: 0 },
      { store: "opensearch", kind: "search", tables: ["agentsearch-chunks"], purged: 42, at, remaining: 0 },
      { store: "object storage", kind: "blob", tables: null, purged: 3, at, remaining: 0 },
      { store: "facts", kind: "sql", tables: ["facts"], purged: 12, at, remaining: 0 },
    ],
    purged_total: 42 + 42 + 3 + 12,
    not_covered: ["backups (expire within 35 days)", "the source system itself"],
  };
  return [
    { ...base, id: ERASURE_IDS.running, kind: "user", reason: "subject_request", state: "running", subject_key: "5b2f9a10-0000-4000-8000-0000000f0f0f", subject: { email: "former.employee@acme.test" }, requested_at: ago(30), run_after: ago(30), due_at: ago(6), started_at: ago(29), overdue: true },
    { ...base, id: ERASURE_IDS.completed, kind: "document", reason: "admin_request", state: "completed", subject_key: OLD_DOC_ID, subject: { title: "Old pricing sheet", connector: "Finance drive" }, requested_at: ago(100), run_after: ago(100), due_at: ago(76), started_at: ago(99.8), completed_at: at, receipt, receipt_digest: fakeHex(`receipt:${ERASURE_IDS.completed}`) },
    { ...base, id: ERASURE_IDS.scheduled, kind: "document", reason: "source_deleted", state: "scheduled", subject_key: "files:eng/old-roadmap", subject: { title: "Old roadmap draft", connector: "Team docs" }, requested_by: null, requested_at: ago(4), run_after: ahead(1), due_at: ahead(20) },
    { ...base, id: ERASURE_IDS.failed, kind: "document", reason: "retention", state: "failed", subject_key: "gdrive:1StaleExport", subject: { title: "Stale export", connector: "Finance drive" }, requested_by: null, requested_at: ago(60), run_after: ago(60), due_at: ago(36), started_at: ago(59), error: "opensearch unreachable: connection refused (the request will be retried)" },
  ];
}
let erasures: ErasureRequest[] | null = null;
const getErasures = () => (erasures ??= seedErasures());

let tombstones: Tombstone[] | null = null;
const getTombstones = (ctx: AdminCtx): Tombstone[] =>
  (tombstones ??= [
    { connector_id: SLOTS.drive.id, connector_name: slotInfo("drive", ctx).name, source_key: `sha256:${fakeHex("tomb1", 16)}…`, persistent: true, request_id: ERASURE_IDS.completed, request_state: "completed", created_at: ago(99.5) },
    { connector_id: SLOTS.files.id, connector_name: slotInfo("files", ctx).name, source_key: `sha256:${fakeHex("tomb2", 16)}…`, persistent: false, request_id: ERASURE_IDS.scheduled, request_state: "scheduled", created_at: ago(4) },
  ]);

function newErasure(kind: "document" | "user", subject_key: string, subject: Record<string, unknown>): ErasureRequest {
  return {
    id: uid(),
    kind,
    reason: "admin_request",
    state: "scheduled",
    subject_key,
    subject,
    requested_by: ALICE,
    requested_at: new Date().toISOString(),
    run_after: ahead(0.1),
    due_at: ahead(24),
    started_at: null,
    completed_at: null,
    overdue: false,
    error: null,
    receipt: null,
    receipt_digest: null,
  };
}

const RETENTION_KINDS = ["runs", "superseded_versions", "deleted_documents", "unseen_documents", "legal_hold"];
let retention: RetentionPolicy[] | null = null;
const getRetention = () =>
  (retention ??= [
    { kind: "runs", connector_id: null, days: 180, updated_by: ALICE, updated_at: ago(52) },
    { kind: "superseded_versions", connector_id: SLOTS.drive.id, days: 14, updated_by: ALICE, updated_at: ago(200) },
    { kind: "legal_hold", connector_id: SLOTS.sp.id, days: null, updated_by: ALICE, updated_at: ago(80) },
  ]);

// ---------- 6. SCIM tokens, other members' keys ----------

const SCIM_SEED_IDS = { active: "scim-0001", revoked: "scim-0002" };
let scimTokens: ScimToken[] | null = null;
const getScim = () =>
  (scimTokens ??= [
    { id: SCIM_SEED_IDS.active, prefix: "scim_Ent01xK", source: "entra", label: "Entra provisioning", created_at: ago(400), last_used_at: ago(2), revoked_at: null },
    { id: SCIM_SEED_IDS.revoked, prefix: "scim_Okt09pQ", source: "okta", label: "Okta pilot", created_at: ago(900), last_used_at: ago(300), revoked_at: ago(100) },
  ]);

interface KeyRowLike {
  id: string;
  label: string | null;
  prefix: string;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
}
const memberKeys = new Map<string, KeyRowLike[]>();
const keysOf = (userId: string): KeyRowLike[] => {
  let list = memberKeys.get(userId);
  if (!list) {
    list = [
      { id: `mk-${uid()}`, label: "laptop", prefix: `ask_${randToken(8)}`, created_at: ago(200), last_used_at: ago(3), revoked_at: null },
      { id: `mk-${uid()}`, label: "notebook", prefix: `ask_${randToken(8)}`, created_at: ago(80), last_used_at: null, revoked_at: null },
      { id: `mk-${uid()}`, label: "old script", prefix: `ask_${randToken(8)}`, created_at: ago(1200), last_used_at: ago(900), revoked_at: ago(500) },
    ];
    memberKeys.set(userId, list);
  }
  return list;
};

// ---------- 7-8. access explain, audience, overshared ----------

function explain(userInput: string, doc: WorldDoc, ctx: AdminCtx) {
  const person = findPerson(userInput);
  const account = ctx.users().find((u) => u.email === person?.email || u.id === userInput);
  const known = !!person;
  const email = person?.email ?? (userInput.includes("@") ? userInput.replace(/^user:/, "") : null);
  const nm = person?.name ?? person?.email.split("@")[0] ?? userInput;
  const entries = (effect: "allow" | "deny"): (AclEntry & { effect: string; reach: number })[] =>
    doc.acl
      .filter((e) => e.effect === effect)
      .map((e) => {
        const m = entryMeta(e.key);
        return { key: e.key, kind: m.kind, display_name: m.name, resolved: m.resolved, matched: !!person && !!matchPath(person, e), broad: m.broad, effect, reach: POPULATION.filter((x) => matchPath(x, e)).length };
      });
  const allow = entries("allow");
  const deny = entries("deny");
  const paths = person ? doc.acl.map((e) => matchPath(person, e)).filter((x): x is AccessPath => !!x) : [];
  const denyPath = paths.find((x) => x.effect === "deny");
  const allowPath = paths.find((x) => x.effect === "allow");
  let decision: string;
  let summary: string;
  if (!person) {
    decision = "no_matching_allow";
    summary = `No user or group matches "${userInput}", so no allow entry on this document can apply to them.`;
  } else if (person.state !== "active") {
    decision = "user_inactive";
    summary = `${nm} is inactive in the directory, so they cannot see any document.`;
  } else if (!doc.acl.length) {
    decision = "no_acl";
    summary = `${nm} cannot see this document: the source recorded no permissions for it, so it is hidden from everyone.`;
  } else if (denyPath) {
    decision = "denied";
    const last = denyPath.via[denyPath.via.length - 1];
    summary = `${nm} cannot see this document: the deny entry ${denyPath.key} matches${denyPath.via.length > 1 ? ` through ${last.display_name ?? last.key}` : ""}.`;
  } else if (allowPath) {
    decision = "allowed";
    const chain = allowPath.special ? (allowPath.special === "public" ? "the document is shared with anyone" : "the document is shared with the whole company") : allowPath.via.map((h) => h.display_name ?? h.key.replace(/^(user|group):/, "")).join(" is in ").replace(/ is in /g, " is in ") + ", which the document allows";
    summary = `${nm} can see this document: ${chain}.`;
  } else {
    decision = "no_matching_allow";
    summary = `${nm} cannot see this document: none of its ${allow.length} allow ${allow.length === 1 ? "entry" : "entries"} includes ${nm}, directly or through a group.`;
  }
  const asker = findPerson(ALICE)!;
  return {
    user: {
      key: person ? userKey(person) : `user:${email ?? userInput}`,
      email: person?.email ?? email,
      display_name: person?.name ?? null,
      state: person?.state ?? "unknown",
      has_account: !!account,
      role: account?.role ?? null,
      known,
    },
    document: docRef(doc, ctx),
    visible: decision === "allowed",
    decision,
    summary,
    allow,
    deny,
    paths,
    asker_can_see: visibleFor(asker, doc),
    consistent: true,
    effective_keys: person && person.state === "active" ? closure(userKey(person)).size + 2 : 0,
  };
}

function audience(doc: WorldDoc, limit: number, offset: number, ctx: AdminCtx): Audience {
  const seeing = POPULATION.filter((x) => visibleFor(x, doc)).sort((a, b) => a.email.localeCompare(b.email));
  const grants: AudienceGrant[] = doc.acl.map((e) => {
    const m = entryMeta(e.key);
    return { key: e.key, effect: e.effect, kind: m.kind, display_name: m.name, resolved: m.resolved, reach: POPULATION.filter((x) => matchPath(x, e)).length, broad: m.broad };
  });
  const page = seeing.slice(offset, offset + limit);
  return {
    document: docRef(doc, ctx),
    population: POPULATION.length,
    count: seeing.length,
    ratio: Math.round((seeing.length / POPULATION.length) * 100) / 100,
    grants,
    users: page.map((x) => ({ key: userKey(x), email: x.email, display_name: x.name, has_account: true })),
    next_offset: offset + limit < seeing.length ? offset + limit : null,
  };
}

const THRESHOLD = { ratio: 0.5, large_group: 25 };
const SENSITIVE_TITLE = /salary|compensation|performance|confidential|board|incident|nda|payroll|pricing/i;
const REASON_ORDER = ["public", "domain", "everyone", "link", "large_group", "broad_reach"];
let overCache: OversharedItem[] | null = null;
function oversharedAll(): OversharedItem[] {
  if (overCache) return overCache;
  const items: OversharedItem[] = [];
  for (const d of WORLD) {
    const reach = POPULATION.filter((x) => visibleFor(x, d)).length;
    const ratio = reach / POPULATION.length;
    const reasons: OversharedItem["reasons"] = [];
    for (const e of d.acl.filter((x) => x.effect === "allow")) {
      const b = entryMeta(e.key).broad;
      if (b) reasons.push({ kind: b as OverReasonKind, key: e.key, reach: POPULATION.filter((x) => matchPath(x, e)).length });
    }
    if (ratio > THRESHOLD.ratio) reasons.push({ kind: "broad_reach", key: null, reach });
    if (!reasons.length) continue;
    reasons.sort((a, b) => REASON_ORDER.indexOf(a.kind) - REASON_ORDER.indexOf(b.kind));
    const sensitivity: OversharedItem["sensitivity"] = [];
    if (d.doc_type === "contract") sensitivity.push({ kind: "doc_type", value: "contract" });
    const t = d.title.match(SENSITIVE_TITLE);
    if (t) sensitivity.push({ kind: "title", value: t[0].toLowerCase() });
    const c = SLOTS[d.slot];
    items.push({
      doc_id: d.id,
      title: d.title,
      uri: d.uri,
      connector_id: c.id,
      connector_name: c.name,
      connector_kind: c.kind,
      doc_type: d.doc_type === "contract" ? "contract" : d.doc_type,
      reach,
      ratio: Math.round(ratio * 100) / 100,
      score: Math.round(ratio * (1 + sensitivity.length * 0.8) * 100) / 100 + (reasons.some((r) => r.kind === "public") ? 0.5 : 0),
      reasons,
      sensitivity,
      sensitive: sensitivity.length > 0,
    });
  }
  items.sort((a, b) => b.score - a.score || (a.title ?? "").localeCompare(b.title ?? ""));
  return (overCache = items);
}

function oversharedReport(q: URLSearchParams, ctx: AdminCtx): OversharedReport {
  const all = oversharedAll();
  const by_reason: Record<string, number> = { public: 0, domain: 0, everyone: 0, link: 0, large_group: 0, broad_reach: 0 };
  for (const it of all) for (const k of new Set(it.reasons.map((r) => r.kind))) by_reason[k] = (by_reason[k] ?? 0) + 1;
  const connector = q.get("connector_id");
  const minRatio = q.get("min_ratio") ? Number(q.get("min_ratio")) : 0;
  const sensitiveOnly = q.get("sensitive_only") === "true";
  const filtered = all.filter((x) => (!connector || x.connector_id === connector) && x.ratio >= minRatio && (!sensitiveOnly || x.sensitive));
  const limit = Math.max(1, num(q.get("limit"), 50, 200));
  const offset = num(q.get("offset"), 0, 100000);
  void ctx;
  return {
    population: POPULATION.length,
    threshold: THRESHOLD,
    summary: { documents: 236, flagged: all.length, sensitive_flagged: all.filter((x) => x.sensitive).length, by_reason },
    total: filtered.length,
    items: filtered.slice(offset, offset + limit),
    next_offset: offset + limit < filtered.length ? offset + limit : null,
  };
}

// ---------- 9. probes ----------

type ProbeRow = AccessProbe;
function checkProbe(p: ProbeRow): void {
  const person = findPerson(p.user_key);
  const doc = findDoc(p.doc_id);
  p.last_checked_at = new Date().toISOString();
  if (!person || !doc) {
    p.last_result = "error";
    p.last_visible = null;
    return;
  }
  const visible = visibleFor(person, doc);
  p.last_visible = visible;
  p.last_result = visible === (p.expect === "allow") ? "pass" : "fail";
}
let probes: ProbeRow[] | null = null;
function getProbes(): ProbeRow[] {
  if (!probes) {
    const mk = (id: string, user: string, doc: string, expect: "deny" | "allow", note: string, hours: number): ProbeRow => {
      const p: ProbeRow = { id, user_key: `user:${user}`, doc_id: doc, doc_title: findDoc(doc)?.title ?? null, expect, note, last_result: null, last_visible: null, last_checked_at: null, created_at: ago(hours) };
      checkProbe(p);
      p.last_checked_at = ago(5.5);
      return p;
    };
    probes = [
      mk("probe-1", "frank@contractor.test", SALARY_ID, "deny", "Contractors must never see pay data", 8),
      mk("probe-2", "ann@acme.test", Q3_ID, "allow", "EMEA finance reads the quarterly report", 8),
      mk("probe-3", "bob@acme.test", REVIEWS_ID, "deny", "Only HR reads performance reviews", 7),
    ];
  }
  return probes;
}
const probeList = () => {
  const items = getProbes();
  return { items, passed: items.filter((x) => x.last_result === "pass").length, failed: items.filter((x) => x.last_result === "fail").length, unchecked: items.filter((x) => x.last_result === null).length };
};

// ---------- dispatcher ----------

export async function adminRoute(method: string, p: string, url: URL, body: Record<string, unknown>, role: Role, ctx: AdminCtx): Promise<Response | null> {
  const q = url.searchParams;
  const gate = (perm: Permission): Response | null => (can(role, perm) ? null : forbidden());

  // Keys of another member: /v1/keys?user_id=X and /v1/keys/{id}?user_id=X (admin only); own keys stay in mock.ts.
  if (p === "/v1/keys" || /^\/v1\/keys\/[^/]+$/.test(p)) {
    const target = q.get("user_id");
    if (!target || target === ALICE_ID) return null;
    const g = gate("users.manage");
    if (g) return g;
    const user = ctx.users().find((u) => u.id === target);
    // Service accounts (and unknown ids) fall through to the existing handling in mock.ts.
    if (!user) return null;
    const list = keysOf(user.id);
    if (p === "/v1/keys" && method === "GET") return json(list);
    if (p === "/v1/keys" && method === "POST") {
      const api_key = `ask_${randToken(32)}`;
      const row: KeyRowLike = { id: `mk-${uid()}`, label: (body.label as string) || null, prefix: api_key.slice(0, 12), created_at: new Date().toISOString(), last_used_at: null, revoked_at: null };
      list.unshift(row);
      return json({ id: row.id, api_key, prefix: row.prefix }, 201);
    }
    if (method === "DELETE" && p !== "/v1/keys") {
      const k = list.find((x) => x.id === p.split("/")[3]);
      if (!k) return err(404, "not_found", "key not found");
      k.revoked_at = k.revoked_at ?? new Date().toISOString();
      return noContent();
    }
    return null;
  }
  if (!p.startsWith("/v1/tenant/")) return null;
  const t = p.slice("/v1/tenant".length);
  let g: Response | null;

  // setup
  if (t === "/setup" && method === "GET") return gate("tenant.manage") ?? json(setupReport());

  // models
  if (t === "/models" && method === "GET") {
    if ((g = gate("models.read"))) return g;
    if (ctx.bearer.includes("badmodels")) {
      const error = "model configuration is invalid: preset t1 references an unknown endpoint \"vllm-eu\"";
      return json({ preset: null, local_models_only: false, pinned: null, error, problems: [error], stages: STAGES, tiers: TIERS, routes: [], models: [], endpoints: [], doctor: { enabled: true, results_file: false, running: null } });
    }
    return json(modelsReport());
  }
  if (t === "/models/doctor" && method === "POST") return gate("models.manage") ?? (await runDoctor(body, ctx.signal));

  // directory
  if (t === "/directory" && method === "GET") return gate("directory.read") ?? json({ sources: directorySources() });

  // coverage
  if (t === "/coverage" && method === "GET") return gate("coverage.read") ?? json(coverageReport(ctx));

  // audit: /audit and /audit.csv are served by mock.ts once the role passes
  if (t === "/audit" || t === "/audit.csv" || t === "/audit.json" || t === "/audit/verify") {
    if (method !== "GET") return null;
    if ((g = gate("audit.read"))) return g;
    const empty = ctx.bearer.includes("empty");
    if (t === "/audit.json") {
      const limit = Math.max(1, num(q.get("limit"), 1000, 100000));
      const filters: Record<string, string> = {};
      for (const k of ["actor", "action", "since", "until", "user_id", "doc_id"]) if (q.get(k)) filters[k] = q.get(k)!;
      return json({ exported_at: new Date().toISOString(), filters, items: ctx.auditFiltered(url, empty).slice(0, limit).map(exportItem) });
    }
    if (t === "/audit/verify") {
      const rows = empty ? [] : ctx.auditFiltered(new URL("http://mock/"), false);
      const head = rows.reduce((m, r) => Math.max(m, r.seq ?? 0), 0);
      if (ctx.bearer.includes("tamper"))
        return json({ ok: false, rows: rows.length, head_seq: head, redacted: 0, problems: [`row seq ${Math.max(1, head - 20)}: entry_hash does not match the stored contents`, `rows after seq ${Math.max(1, head - 20)}: the hash chain is broken (prev_hash mismatch)`] });
      return json({ ok: true, rows: rows.length, head_seq: head, redacted: 0, problems: [] });
    }
    return null;
  }

  // access review
  if (t.startsWith("/access/")) {
    if ((g = gate("access.review"))) return g;
    const limit = Math.max(1, num(q.get("limit"), 20, 100));
    if (t === "/access/connectors" && method === "GET") return json(connectorsReport(ctx));
    if (t === "/access/documents" && method === "GET") {
      const term = (q.get("q") ?? "").trim().toLowerCase();
      const items = WORLD.filter((d) => !term || d.title.toLowerCase().includes(term)).slice(0, limit).map((d) => {
        const { acl_set_id: _a, ...ref } = docRef(d, ctx);
        void _a;
        return ref;
      });
      return json({ items });
    }
    if (t === "/access/principals" && method === "GET") {
      const term = (q.get("q") ?? "").trim().toLowerCase();
      const kind = q.get("kind");
      const users: AccessPrincipal[] = PEOPLE.map((x) => ({ key: userKey(x), kind: x.kind, display_name: x.name, state: x.state, has_account: x.state === "active" && x.kind === "user", members: null }));
      const groups: AccessPrincipal[] = Object.entries(GROUPS).map(([key, v]) => ({ key, kind: "group", display_name: v.name, state: "active", has_account: false, members: v.members }));
      const pool = kind === "group" ? groups : kind === "user" ? users : [...users, ...groups];
      return json({ items: pool.filter((x) => !term || x.key.toLowerCase().includes(term) || (x.display_name ?? "").toLowerCase().includes(term)).slice(0, limit) });
    }
    if (t === "/access/explain" && method === "GET") {
      const u = q.get("user");
      if (!u || !q.get("doc_id")) return err(422, "validation_error", "user and doc_id are required");
      const doc = findDoc(q.get("doc_id"));
      if (!doc) return err(404, "not_found", "document not found");
      return json(explain(u, doc, ctx));
    }
    if (t === "/access/audience" && method === "GET") {
      if (!q.get("doc_id")) return err(422, "validation_error", "doc_id is required");
      const doc = findDoc(q.get("doc_id"));
      if (!doc) return err(404, "not_found", "document not found");
      return json(audience(doc, Math.max(1, num(q.get("limit"), 50, 200)), num(q.get("offset"), 0, 100000), ctx));
    }
    if (t === "/access/overshared" && method === "GET") return json(oversharedReport(q, ctx));
    if (t === "/access/probes" && method === "GET") return json(probeList());
    if (t === "/access/probes" && method === "POST") {
      const user = String(body.user ?? "").trim();
      const expect = body.expect;
      if (!user || (expect !== "deny" && expect !== "allow")) return err(422, "validation_error", "user and expect (deny or allow) are required");
      const doc = findDoc(String(body.doc_id ?? ""));
      if (!doc) return err(404, "not_found", "document not found");
      const person = findPerson(user);
      const row: ProbeRow = { id: `probe-${uid().slice(0, 8)}`, user_key: person ? userKey(person) : `user:${user.replace(/^user:/, "")}`, doc_id: doc.id, doc_title: doc.title, expect, note: body.note ? String(body.note) : null, last_result: null, last_visible: null, last_checked_at: null, created_at: new Date().toISOString() };
      checkProbe(row);
      getProbes().push(row);
      return json(row, 201);
    }
    if (t === "/access/probes/run" && method === "POST") {
      getProbes().forEach(checkProbe);
      return json(probeList());
    }
    const pm = t.match(/^\/access\/probes\/([^/]+)$/);
    if (pm && method === "DELETE") {
      const list = getProbes();
      const i = list.findIndex((x) => x.id === pm[1]);
      if (i < 0) return err(404, "not_found", "probe not found");
      list.splice(i, 1);
      return noContent();
    }
    return null;
  }

  // erasure
  if (t === "/erasure-requests" || t.startsWith("/erasure-requests/") || t === "/erasure-tombstones" || t === "/retention") {
    const write = method !== "GET" && !(method === "POST" && /^\/erasure-requests\/[^/]+\/verify$/.test(t));
    if ((g = gate(write ? "erasure.manage" : "erasure.read"))) return g;
    const list = getErasures();
    if (t === "/erasure-requests" && method === "GET") {
      const state = q.get("state");
      const kind = q.get("kind");
      const items = list
        .filter((r) => (!state || r.state === state) && (!kind || r.kind === kind))
        .sort((a, b) => b.requested_at.localeCompare(a.requested_at))
        .slice(0, Math.max(1, num(q.get("limit"), 50, 500)));
      return json({ items });
    }
    if (t === "/erasure-requests/documents" && method === "POST") {
      const id = String(body.doc_id ?? "").trim();
      if (!id) return err(422, "validation_error", "doc_id is required");
      const doc = findDoc(id);
      if (!doc) return err(404, "not_found", "document not found");
      if (list.some((r) => r.subject_key === id && (r.state === "scheduled" || r.state === "running"))) return err(409, "erasure_pending", "An erasure for this document is already scheduled or running");
      const r = newErasure("document", id, { title: doc.title, connector: slotInfo(doc.slot, ctx).name });
      list.unshift(r);
      return json(r, 202);
    }
    if (t === "/erasure-requests/users" && method === "POST") {
      const id = String(body.user_id ?? "").trim();
      if (!id) return err(422, "validation_error", "user_id is required");
      if (id === ALICE_ID) return err(409, "self_erasure", "You cannot erase your own account");
      const user = ctx.users().find((u) => u.id === id);
      if (!user) return err(404, "not_found", "user not found");
      if (list.some((r) => r.subject_key === id && (r.state === "scheduled" || r.state === "running"))) return err(409, "erasure_pending", "An erasure for this person is already scheduled or running");
      const r = newErasure("user", id, { email: user.email });
      list.unshift(r);
      return json(r, 202);
    }
    const em = t.match(/^\/erasure-requests\/([^/]+)(\/verify)?$/);
    if (em && em[1] !== "documents" && em[1] !== "users") {
      const r = list.find((x) => x.id === em[1]);
      if (!r) return err(404, "not_found", "erasure request not found");
      if (!em[2] && method === "GET") return json(r);
      if (em[2] && method === "POST") {
        if (r.state !== "completed" || !r.receipt) return err(409, "not_completed", "Only a completed erasure has a receipt to verify");
        const sid = body.subject_id ? String(body.subject_id) : null;
        const remaining: Record<string, number> = {};
        for (const s of r.receipt.stores) remaining[s.store] = s.remaining ?? 0;
        const subject_matches = sid === null ? null : sid === r.subject_key;
        const digest_ok = r.receipt_digest === fakeHex(`receipt:${r.id}`);
        return json({ request_id: r.id, digest_ok, receipt_digest: r.receipt_digest, subject_matches, remaining, verified: digest_ok && subject_matches !== false && Object.values(remaining).every((n) => n === 0) });
      }
      return null;
    }
    if (t === "/erasure-tombstones" && method === "GET") return json({ items: getTombstones(ctx) });
    if (t === "/erasure-tombstones" && method === "DELETE") {
      const cid = String(body.connector_id ?? "");
      const sid = String(body.source_id ?? "");
      if (!cid || !sid) return err(422, "validation_error", "connector_id and source_id are required");
      const ts = getTombstones(ctx);
      const i = ts.findIndex((x) => x.connector_id === cid && (x.request_state === "completed" || x.request_state === "failed"));
      if (i < 0) return err(404, "not_found", "No finished tombstone for that source (or its erasure is still running)");
      ts.splice(i, 1);
      return noContent();
    }
    if (t === "/retention") {
      const pol = getRetention();
      if (method === "GET") return json({ policies: pol, defaults: { runs: 90, superseded_versions: 30, deleted_documents: 0.04, unseen_documents: null }, erasure_sla_hours: 24 });
      if (method === "PUT") {
        const kind = String(body.kind ?? "");
        if (!RETENTION_KINDS.includes(kind)) return err(422, "validation_error", `kind must be one of ${RETENTION_KINDS.join(", ")}`);
        const cid = body.connector_id ? String(body.connector_id) : null;
        if (cid && !Object.values(SLOTS).some((s) => s.id === cid) && !ctx.connectors().some((c) => c.id === cid)) return err(404, "not_found", "connector not found");
        const days = kind === "legal_hold" ? null : body.days === null || body.days === undefined ? null : Number(body.days);
        if (days !== null && (!Number.isFinite(days) || days < 0)) return err(422, "validation_error", "days must be a positive number or null");
        let row = pol.find((x) => x.kind === kind && x.connector_id === cid);
        if (!row) {
          row = { kind, connector_id: cid, days, updated_by: ALICE, updated_at: "" };
          pol.push(row);
        }
        Object.assign(row, { days, updated_by: ALICE, updated_at: new Date().toISOString() });
        return json(row);
      }
      if (method === "DELETE") {
        const kind = q.get("kind");
        const cid = q.get("connector_id") || null;
        const i = pol.findIndex((x) => x.kind === kind && x.connector_id === cid);
        if (i < 0) return err(404, "not_found", "policy not found");
        pol.splice(i, 1);
        return noContent();
      }
    }
    return null;
  }

  // SCIM tokens
  if (t === "/scim-tokens" || t.startsWith("/scim-tokens/")) {
    if ((g = gate("scim.manage"))) return g;
    const list = getScim();
    if (t === "/scim-tokens" && method === "GET") return json({ tokens: list });
    if (t === "/scim-tokens" && method === "POST") {
      const source = String(body.source ?? "");
      if (!["entra", "okta", "generic"].includes(source)) return err(422, "validation_error", "source must be entra, okta or generic");
      const token = `scim_${randToken(40)}`;
      const row: ScimToken = { id: `scim-${uid().slice(0, 8)}`, prefix: token.slice(0, 12), source, label: body.label ? String(body.label) : null, created_at: new Date().toISOString(), last_used_at: null, revoked_at: null };
      list.unshift(row);
      return json({ id: row.id, token, prefix: row.prefix, source, label: row.label, created_at: row.created_at, scim_base_path: "/scim/v2" }, 201);
    }
    const sm = t.match(/^\/scim-tokens\/([^/]+)$/);
    if (sm && method === "DELETE") {
      const row = list.find((x) => x.id === sm[1]);
      if (!row) return err(404, "not_found", "token not found");
      row.revoked_at = row.revoked_at ?? new Date().toISOString();
      return noContent();
    }
    return null;
  }
  return null;
}
