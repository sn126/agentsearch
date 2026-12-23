import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AS_", env_file=str(REPO_ROOT / ".env"), extra="ignore")

    database_url: str = "postgresql://as_app:as_app@localhost:5433/agentsearch"
    system_database_url: str = "postgresql://as_system:as_system@localhost:5433/agentsearch"
    opensearch_url: str = "http://localhost:9201"
    valkey_url: str = "redis://localhost:6380/0"
    tei_embed_url: str = "http://localhost:8081"
    tei_rerank_url: str = "http://localhost:8082"
    tei_rerank_fast_url: str = "http://localhost:8083"
    llm_gateway_url: str = "http://localhost:8090"
    llm_provider: str = "fake"  # "anthropic" (= "routed": real endpoints per llm/routing.py) | "fake"
    model: str = "claude-opus-5-5"  # set explicitly, it pins every stage to this model (original behaviour)
    # Model layer (llm/routing.py, llm/capabilities.py)
    model_preset: str = "t1"  # t1 (Claude: Sonnet 5.5 for lite/base, Opus 5.5 for core/pro) | t1-opus | t2
    models_file: Path | None = None  # TOML: endpoints, model descriptors, per-stage overrides
    model_doctor_file: Path = REPO_ROOT / ".data" / "model_doctor.json"  # `agentsearch model doctor --save`
    local_models_only: bool = False  # fail closed: every stage must route to a local endpoint; no web search
    admin_model_doctor: bool = True  # admins may run the model doctor from the console (a few short model calls)
    anthropic_platform: Literal["api", "bedrock", "vertex"] = "api"  # Claude via the API, Bedrock or Vertex
    anthropic_region: str | None = None  # bedrock / vertex
    anthropic_project_id: str | None = None  # vertex
    openai_compat_base_url: str | None = None  # e.g. http://localhost:11434/v1 (Ollama), http://vllm:8000/v1
    openai_compat_model: str | None = None  # served model id, e.g. qwen3.8:27b
    openai_compat_api_key_env: str | None = None  # NAME of the env var holding its key (unset: no auth)
    openai_compat_local: bool = False  # the endpoint is inside the deployment's boundary
    openai_compat_context_tokens: int = 32_768
    openai_compat_params_b: float | None = None
    gateway_internal_token: str = "dev-internal-token"
    object_store_dir: Path = REPO_ROOT / ".data" / "objects"
    # Raw copies: off by default. Text lives in document_version.text; staged sync batches are deleted
    # once processed. Turn on only to keep raw copies for debugging; erasure still reaches them.
    doc_text_blobs: bool = False  # also write each version's text to the object store (legacy raw copy)
    keep_sync_batches: bool = False  # keep the NDJSON batches a sync stages in the object store after processing
    # Data lifecycle (agentsearch/lifecycle, docs/data-lifecycle.md)
    erasure_sla_hours: float = 24.0  # every erasure completes within this of its request (due_at)
    erasure_source_delete_grace_hours: float = 1.0  # a source deletion is purged after this (re-creation cancels)
    retention_run_days: int | None = 90  # runs (transcripts, answers, events) older than this are deleted
    retention_superseded_days: int | None = 30  # versions superseded longer ago than this are deleted
    retention_unseen_days: int | None = None  # docs of a connector with no completed sync for this long are erased
    staging_orphan_hours: float = 24.0  # staged sync batches older than this are deleted (crashed syncs)
    connectors_project: Path = REPO_ROOT / "connectors"
    embed_dim: int = 384
    chunks_index: str = "as_chunks"
    # Chunk index (agentsearch/index): which backend search reads, and which the projector writes.
    search_backend: Literal["postgres", "opensearch"] = "postgres"
    index_backends: str = ""  # comma-separated writers, e.g. "postgres,opensearch"; empty = search_backend only
    pg_lexical: Literal["auto", "bm25", "tsvector"] = "auto"  # auto: BM25 if pg_textsearch + its index exist
    pg_ef_search: int = 100  # hnsw.ef_search for the kNN recall list (k = 50)
    api_port: int = 8180
    gateway_port: int = 8090
    admin_token: str | None = None  # operator bearer token; unset -> /v1/operator/* return 404
    signup_mode: str = "invite"  # "closed" | "invite"
    default_tenant_budget_usd: float = 10.0
    min_tenant_budget_usd: float = 1.0  # smallest budget the API accepts for invites and operator budgets
    audit_retention_days: int = 365  # access_log rows older than this are deleted daily
    # Task substrate (agentsearch/tasks): worker pools per queue, lease length, polling fallback
    worker_queues: str = "agent:16,ingest:2,system:2"  # queue:slots, comma-separated
    task_lease_s: float = 30.0  # a worker that stops heartbeating loses its tasks after this
    task_poll_s: float = 1.0  # LISTEN/NOTIFY wakes workers at once; this is the fallback poll interval
    task_retention_days: int = 14  # finished task rows are deleted after this
    # Fact layer (agentsearch/facts): extraction tasks on the ingest queue for every new version
    facts_enabled: bool = True  # enqueue extraction for new document versions
    facts_llm: bool = False  # off: T0 (rules, + GLiNER if installed), no LLM spend; on: + the `extract` stage model
    facts_tier: str = "lite"  # run tier whose `extract` stage model extracts (budget reservation tier per document)
    facts_gliner_model: str | None = None  # e.g. urchade/gliner_medium-v2.1 (Apache-2.0); needs `pip install gliner`
    # SSO
    # Legacy Fernet key(s) (before envelope encryption): read only, to decrypt values not yet moved by `secrets reencrypt`.
    secret_key: str | None = None
    # Envelope encryption (crypto/): per-tenant Tink data keys wrapped by this KEK (crypto/kms.py URIs).
    kms_kek_uri: str = "local://default"
    kms_previous_kek_uris: str = ""  # comma-separated KEKs that may still unwrap keysets until `keys rewrap` ran
    kms_local_keyset_file: Path | None = None  # local:// KEK: Tink keyset JSON (mode 0600)
    kms_local_keyset: str | None = None  # local:// KEK inline (JSON or base64 JSON); the file wins if both set
    dek_cache_ttl_s: float = 300.0  # unwrapped tenant keysets stay in process memory this long
    # Browser sessions: HttpOnly cookie + CSRF token; API keys stay for non-browser clients.
    session_cookie_name: str = "as_session"
    session_cookie_secure: bool | None = None  # None: Secure when public_api_url is https
    key_session_ttl_days: float = 30.0  # browser session made by signing in with an API key
    hsts: bool | None = None  # Strict-Transport-Security on API responses; None: when public_api_url is https
    # TLS on internal hops (docs/security.md "TLS"): Postgres, Valkey, TEI/OpenSearch/model endpoints.
    pg_sslmode: str | None = None  # e.g. verify-full; added to both database URLs unless they set sslmode
    pg_sslrootcert: Path | None = None
    pg_sslcert: Path | None = None
    pg_sslkey: Path | None = None
    valkey_ca_file: Path | None = None  # for rediss:// URLs with a private CA
    tls_ca_file: Path | None = None  # CA bundle for https TEI / OpenSearch / internal HTTP endpoints
    # Prompt-injection containment: the model may only use server-side web tools when the operator turns
    # them on, and then only for domains on this allowlist (the gateway refuses anything else; llm/routing.admit).
    agent_web_tools: bool = False
    egress_allowlist: str = ""  # comma-separated domains, e.g. "learn.microsoft.com,docs.python.org"
    public_api_url: str = "http://localhost:8180"  # where browsers reach the API (OIDC redirect URI base)
    web_url: str = "http://localhost:3000"  # the web app; SSO lands on <web_url>/auth/callback#token=...
    session_ttl_hours: float = 12.0
    sso_state_ttl_s: int = 600  # how long a started sign-in may take
    sso_allow_http_localhost: bool = True  # dev only: accept http:// issuers on localhost / 127.0.0.1
    files_base_dir: Path = REPO_ROOT / ".data" / "sources"  # every tenant may use <files_base_dir>/<workspace>/
    # Deployment
    # One public address for web + API; sets public_api_url and web_url unless given. It may carry a path
    # (https://host/agentsearch): see base_path. The web image must be built with the same path (AS_WEB_BASE_PATH).
    public_url: str | None = None
    cors_origins: str = ""  # comma-separated allowed origins; empty = http://localhost:3000 and web_url
    api_host: str = "0.0.0.0"  # bind address of the api and gateway processes (containers keep 0.0.0.0)
    alert_webhook_url: str | None = None  # JSON POST (Slack-compatible `text`) on alert fire/resolve
    alert_spend_usd: float = 50.0  # alert when the deployment's LLM spend this UTC month exceeds this
    # Connect framework: deployment-owned OAuth clients for "Sign in with <provider>"
    oauth_google_client_id: str | None = None
    oauth_google_client_secret: str | None = None
    oauth_mock_issuer: str | None = None  # dev/tests: mock-oauth2-server issuer, e.g. http://localhost:8085/connect
    oauth_mock_client_id: str = "agentsearch-dev"
    oauth_mock_client_secret: str = "mock-secret"
    oauth_provider_overrides: str = ""  # "google=mock": connector manifests naming google use the mock provider
    oauth_state_ttl_s: int = 600  # how long a started connect may take
    handoff_ttl_days: float = 14.0
    # Reranking on CPU hosts: see retrieval/rerank.py
    rerank_profile: Literal["default", "cpu"] = "default"  # "default" | "cpu": fewer candidates, fast model for deep chunks and extract
    rerank_concurrency: int = 1  # rerank requests in flight per process and per model
    rerank_budget_s: float = 10.0  # wall-clock rerank budget per search/extract call (deep: 2x); then retrieval order
    # Tracing (agentsearch/tracing.py): OTLP http/protobuf base URL, e.g. http://otel-collector:4318. Unset, and no
    # standard OTEL_EXPORTER_OTLP_ENDPOINT either: tracing off. OTEL_SDK_DISABLED=true always turns it off.
    otel_exporter_otlp_endpoint: str | None = None

    @model_validator(mode="after")
    def _derive_public_urls(self) -> "Settings":
        if self.public_url:
            base = self.public_url.rstrip("/")
            if "public_api_url" not in self.model_fields_set:
                self.public_api_url = base
            if "web_url" not in self.model_fields_set:
                self.web_url = base
        if not re.fullmatch(r"(/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)*", self.base_path):  # it goes into cookies and headers
            raise ValueError("the path of AS_PUBLIC_URL / AS_PUBLIC_API_URL may only contain letters, digits and ._~-")
        return self

    @property
    def base_path(self) -> str:
        """Path prefix the API is published under ("/agentsearch"), or "" at the root of its origin. The one source
        for the request prefix (api/base_path.py), cookie paths and links to the API's own pages."""
        return urlsplit(self.public_api_url).path.rstrip("/")

    @property
    def cookie_path(self) -> str:
        """Under a prefix the origin hosts other pages: keep our cookies out of requests to them."""
        return self.base_path or "/"

    def cookie_secure(self) -> bool:
        if self.session_cookie_secure is not None:
            return self.session_cookie_secure
        return self.public_api_url.startswith("https://")

    def hsts_on(self) -> bool:
        return self.hsts if self.hsts is not None else self.public_api_url.startswith("https://")

    def pg_kwargs(self) -> dict[str, str]:
        """libpq TLS parameters for both pools (a URL that already names sslmode keeps its own)."""
        out = {"sslmode": self.pg_sslmode} if self.pg_sslmode else {}
        for k in ("sslrootcert", "sslcert", "sslkey"):
            v = getattr(self, f"pg_{k}")
            if v:
                out[k] = str(v)
        return out

    def httpx_verify(self) -> str | bool:
        """`verify=` for internal HTTPS clients: the private CA bundle if configured, else the system store."""
        return str(self.tls_ca_file) if self.tls_ca_file else True

    def cors_origin_list(self) -> list[str]:
        given = [_origin(o.strip()) for o in self.cors_origins.split(",") if o.strip()]
        return sorted(set(given)) if given else sorted({"http://localhost:3000", _origin(self.web_url)})


def _origin(url: str) -> str:
    """scheme://host[:port] of a URL (browsers send origins without a path); other values ("*") unchanged."""
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else url.rstrip("/")


@lru_cache
def settings() -> Settings:
    return Settings()
