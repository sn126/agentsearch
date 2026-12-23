# Security design

This page covers how agentsearch protects stored secrets, the audit trail, roles, browser sessions and internal
network hops, how it contains prompt injection, and how the database roles and row-level security fit managed Postgres. Operational steps (rollout, rotation) are in
[operations.md](operations.md). `agentsearch <command>` below
means `python -m agentsearch.cli <command>` (inside the api container on a deployment).

Tests: `backend/tests/security/` (authz matrix, cookies and CSRF, headers, audit chain, envelope keys, TLS,
prompt injection, RLS and the system role), `backend/tests/ee/test_kms_plugins.py`, `backend/tests/ee/test_siem.py`,
`web/tests/security.test.ts` (CSP) and `web/tests/injection.test.ts` (rendering).

## 1. Envelope encryption of stored secrets

**What is encrypted.** Connector secrets (`connector.config` values stored as `{"__enc": ...}`), directory sync
credentials (`directory_source.config`, sealed the same way) and SSO client secrets
(`tenant_oidc.client_secret_enc`). Nothing else in the schema holds a reversible secret: API keys, session tokens
and SCIM tokens are stored as SHA-256 hashes.

**Design.** It is a two-level key hierarchy, the same shape as a TLS session key under a long-term key.

- Each tenant has a **data-encryption key set** (DEK, a Tink AES-256-GCM keyset) in `tenant_keyset`. It is created
  lazily on the first encryption.
- The keyset is stored only **wrapped** by a **key-encryption key** (KEK). The associated data is
  `agentsearch-tenant-keyset:<tenant id>`, so a wrapped keyset copied onto another tenant's row does not open.
- A value is `as2:` + base64url(Tink ciphertext). Its associated data is `agentsearch:<tenant id>:<purpose>`
  (`connector_secret`, `oidc_client_secret`). A ciphertext moved to another tenant or another field fails to
  decrypt.
- Unwrapped keysets are cached in process for `AS_DEK_CACHE_TTL_S` (300 s).
- The KEK is addressed by a URI and resolved through a plugin registry (`crypto/kms.py`):

| URI | Where | Auth / config |
| --- | --- | --- |
| `local://default` | core | `AS_KMS_LOCAL_KEYSET_FILE` (Tink JSON keyset file, mode 0600/0400) or `AS_KMS_LOCAL_KEYSET` |
| `aws-kms://<key ARN or id>` | ee | `AWS_REGION`, `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`[/`AWS_SESSION_TOKEN`]; `AS_KMS_AWS_ENDPOINT` |
| `azure-kv://<vault host>/keys/<name>[/<version>]` | ee | `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`; RSA-OAEP-256 wrap |
| `gcp-kms://projects/<p>/locations/<l>/keyRings/<r>/cryptoKeys/<k>` | ee | `GOOGLE_APPLICATION_CREDENTIALS` (service account) or `AS_KMS_GCP_ACCESS_TOKEN` |
| `openbao://<host>/<mount>/keys/<name>` (also `vault://`) | ee | `BAO_TOKEN`/`VAULT_TOKEN`, `BAO_NAMESPACE`; `+http` only on loopback |
| `pkcs11:<token label>/<key label>` | ee | `AS_KMS_PKCS11_LIB`, `AS_KMS_PKCS11_PIN`; needs `python-pkcs11` |

`AS_KMS_KEK_URI` is the current KEK. `AS_KMS_PREVIOUS_KEK_URIS` (comma-separated) lists KEKs still accepted for
unwrapping during a migration. A keyset row naming any other URI is refused, so a tampered `kek_uri` column cannot
send unwrap requests to an attacker's KMS. The ee plugins are tested against fakes only, with no live cloud calls.
Two of them carry limits:

- **Azure:** the 2048-bit RSA payload limit is 190 bytes (158 bytes of keyset after the AAD binding). A one-key
  AES-256-GCM keyset fits; rotation keeps more keys, so the plugin needs RSA-3072/4096 or prompt
  `drop-old-deks`. See the open issues.
- **PKCS#11:** exercised against a mock session only. It has not been tested on a real HSM.

**Legacy values.** Values written before 1.7 are Fernet tokens under `AS_SECRET_KEY`. They stay readable (read-only
path, `crypto/legacy.py`) until `agentsearch secrets reencrypt` rewrites them. After that, `AS_SECRET_KEY` can be
removed; `agentsearch secrets legacy-count` must print 0 first.

**Commands** (`agentsearch keys ...`; they never print key material):

| Command | Effect |
| --- | --- |
| `keys status` | per tenant: KEK URI, key count, primary key id, rewrap/rotation times |
| `keys kek-generate --out FILE` | new local KEK file (0600) |
| `keys kek-rotate --file FILE` | add a new primary key to the local KEK file; old keys still decrypt |
| `keys rewrap [--force]` | rewrap every tenant keyset under the current KEK (`--force` also when the URI did not change, after `kek-rotate`) |
| `keys kek-drop-old --file FILE` | remove non-primary keys from the local KEK file (only after `rewrap --force`) |
| `keys rotate-dek [--tenant ID]` | add a new primary data key per tenant (audited `dek_rotated`) |
| `keys drop-old-deks [--tenant ID]` | remove old data keys (only after `secrets reencrypt`) |
| `secrets reencrypt [--dry-run]` | rewrite every legacy or old-DEK value under the current primary DEK (audited `secrets_reencrypted`) |
| `secrets legacy-count` | values still in the legacy Fernet format |

**Rotation drills** (all in `tests/security/test_envelope_keys.py`):

- *KEK rotation, local:* `kek-rotate`, restart api and worker, `keys rewrap --force`, `kek-drop-old`, restart.
  Every secret still opens, and the old KEK file alone opens nothing.
- *KEK migration* (e.g. local to a KMS): set `AS_KMS_KEK_URI=<new>` and `AS_KMS_PREVIOUS_KEK_URIS=<old>`, restart,
  `keys rewrap`, then remove the previous URI and restart.
- *DEK rotation:* `rotate-dek`, `secrets reencrypt`, `drop-old-deks`.
- *Crypto-shredding:* `envelope.shred(tenant)` deletes the keyset, which makes every secret of that tenant
  unrecoverable. It is for tenant deletion.

**Backups** must contain the KEK. `deploy/prod/backup.sh` copies `/etc/agentsearch/kek.json` (root-only), and
`restore.sh` compares it with the live file. A dump without its KEK has no usable connector or SSO secrets. With a
cloud KMS the key never leaves the KMS; keep the KMS key's deletion protection on.

## 2. Tamper-evident audit log

**Chain.** `access_log` is a per-tenant hash chain, built like an append-only log with a Merkle-style back-link.
A `BEFORE INSERT` trigger (`access_log_zz_chain`, migration 0051) runs as the table owner. It takes the tenant's
`audit_chain_head` row `FOR UPDATE`, which serialises writers per tenant, and assigns:

- `seq` = head + 1, contiguous per tenant.
- `payload_hash` = sha256 over the **payload** columns: `actor_email, actor_label, key_id, query, doc_ids,
  denied_count, request_id, target_type, target_id, details`.
- `prev_hash` = the previous row's `entry_hash`; for the first row, `sha256('agentsearch-audit-genesis:' || tenant)`.
- `entry_hash` = sha256 over the **skeleton**: `tenant_id, seq, at, actor_user_id, actor_kind, action, run_id,
  payload_hash, prev_hash`.

Fields are encoded as `<length>:<text>` (NULL as `~`), `at` as UTC microseconds `YYYY-MM-DDTHH:MI:SS.ffffffZ`,
`doc_ids` as a JSON array, `details` as canonical `jsonb` text. `audit_chain.py` recomputes both hashes in Python
from the same definition; the test suite checks that SQL and Python agree on awkward values (unicode, control
characters, nested JSON).

**Guards.**

- `as_app` (the API role) can only INSERT and SELECT.
- A `BEFORE UPDATE` trigger refuses any change to a skeleton or hash column, for every role including the owner.
  When a payload column changes, it sets `redacted_at`.
- An `AFTER DELETE` trigger (retention) advances `audit_chain_head.pruned_seq`/`pruned_hash`, so the verifier
  knows where the surviving chain must start.

**Verifier.** `agentsearch audit verify [--tenant ID]` (exit 1 on any problem), or `GET /v1/tenant/audit/verify`
(permission `audit.read`, itself audited as `audit_verified`). It checks:

- contiguous `seq` from the pruned anchor;
- `prev_hash` links;
- `entry_hash` for every row;
- `payload_hash` for rows that are not redacted;
- the tail against `audit_chain_head`;
- every stored daily anchor.

An attacker with full database access can recompute a whole chain. **External anchors** catch that:

- the `audit_anchor` task (02:47 daily, `agentsearch audit anchor`) records each tenant's `(seq, head_hash)` in
  `audit_anchor` and in the service log (journald);
- the SIEM exporter ships every row and anchor off the host.

A rewrite then disagrees with the off-host copy. `audit_chain.verify(tenant, anchors=[(seq, hash), ...])` checks
anchors taken from the SIEM or the logs.

**Redaction API for erasure.** Redaction rewrites payload columns in place, as the system role
(`db.system_conn()`), through `lifecycle.audit_redact`. The skeleton, including `payload_hash`, never changes, so
the chain still verifies. A redacted row is verified by its links and skeleton but not its content, and the
verifier reports the count of redacted rows.

| Erasure | Columns rewritten | Kept |
| --- | --- | --- |
| document | `doc_ids` entries for the doc become `erased:<sha256(tenant_id \|\| '\|' \|\| doc_id)>` | everything else |
| user | `query` := NULL; `actor_email`, `actor_label` := `erased:<sha256(tenant_id \|\| '\|' \|\| email)>` on the user's rows; any top-level `details` value equal to the email, on any row (admin events about the user) | `actor_user_id`, `action`, `at`, `run_id`, all hashes |
| always | `redaction_reason`: `erasure:<request id>` (document) or `dsar:<request id>` (user); `redacted_at` is set by the trigger | |

Do not UPDATE `payload_hash`, `prev_hash`, `entry_hash`, `seq`, `at`, `action`, `actor_kind`, `actor_user_id`,
`run_id` or `tenant_id`: the trigger raises `insufficient_privilege`. Retention deletes oldest-first per tenant
(`workflows/audit_retention.py`); deleting from the middle shows up as a `seq gap`.

**Admin events.** `audit.record(conn, tenant_id, action, actor=..., target_type=..., target_id=..., details=...)`
writes in the caller's transaction. `audit.log_event(...)` is fire-and-forget. `action` must be in
`audit.ACCESS_ACTIONS | audit.ADMIN_ACTIONS` and must match `^[a-z][a-z0-9_.]{1,63}$` (DB check). `details` never
holds secrets or tokens.

| Area | Events |
| --- | --- |
| Sign-in | `sign_in`, `sign_out`, `session_revoked`, `sign_in_failed` |
| Members and roles | `user_added`, `user_removed`, `role_changed`, `groups_changed` |
| Keys | `key_created`, `key_revoked`, `service_account_created/updated/deleted` |
| Connectors | `connector_created/updated/deleted`, `connector_sync_started` (and the existing connected/reauth/disconnected) |
| SSO / SCIM | `sso_config_changed/deleted`, `scim_token_created/revoked`, `scim_user_*`, `scim_group_*` |
| Erasure and retention | `erasure_requested`, `erasure_completed`, `retention_changed`, `legal_hold_changed` (`lifecycle/events.py`) |
| Directory sync | `directory_configured`, `directory_removed`, `directory_sync_started` (CLI, actor_kind `operator`), `directory_synced` (each finished sync with its stats, `system`) |
| Model config | `model_doctor_run` (console doctor run: model, measured and declared tier, saved); `model_config_changed` (reserved: routing is deployment configuration) |
| Access review | `access_explained`, `access_audience_viewed`, `overshare_report_viewed`, `access_probe_changed`, `access_probes_run` (the user named is stored as the plain email, so a user erasure redacts it) |
| Audit and keys | `audit_exported` (CSV or JSON, with format, row count and filters), `audit_verified`, `dek_rotated`, `secrets_reencrypted` |
| Operator | `tenant_status_changed`, `budget_changed`, bulk `key_revoked` (actor_kind `operator`) |

`actor_kind` is one of `human`, `service`, `operator`, `scim`, `system`.

**SIEM export (ee).** `AS_SIEM_SINKS` is a JSON list; tokens are named by env var, never inlined. Supported sinks:

- **Microsoft Sentinel**: Azure Monitor Logs Ingestion API with a DCR; the app needs *Monitoring Metrics
  Publisher* on the DCR. This is the first named target.
- **Syslog**: RFC 5424 with a CEF or JSON body, octet-counted over TCP or TLS.
- **JSON webhook** (HTTPS).

Delivery is batched and at-least-once. A cursor per (sink, tenant) advances only after the receiver accepted the
batch; receivers dedupe on (tenant, seq). Anchors are exported too. The table/DCR column list and sample config are
in `backend/src/agentsearch/ee/siem/__init__.py`.

## 3. Roles

Every route carries exactly one explicit policy, and `tests/security/test_authz_matrix.py` fails on any route
without one. The test then calls every route as every role and checks that the role gets 403 exactly when the
permission table says it should.

| Permission | admin | security_admin | member | auditor |
| --- | :-: | :-: | :-: | :-: |
| `self` (own profile, own keys and sessions) | yes | yes | yes | yes |
| `content` (search, extract, documents, chat, research) | yes | yes | yes | no |
| `connectors.read` | yes | yes | yes | no |
| `connectors.manage` | yes | no | no | no |
| `users.manage` (members, roles, service accounts, others' keys) | yes | no | no | no |
| `tenant.manage` (workspace settings) | yes | no | no | no |
| `sso.manage` | yes | yes | no | no |
| `scim.manage` | yes | yes | no | no |
| `audit.read` (audit log, CSV and JSON export, verify) | yes | yes | no | yes |
| `erasure.read` (receipts, request status) | yes | yes | no | yes |
| `erasure.manage` (erasure requests, retention, legal holds, tombstones) | yes | no | no | no |
| `directory.read` (directory sync status) | yes | yes | no | no |
| `models.read` (model routing per stage and tier, doctor results) | yes | yes | no | no |
| `models.manage` (run the model doctor from the console) | yes | no | no | no |
| `access.review` (access explain, document audience, overshared report, connector permission status, access probes) | yes | yes | no | no |
| `coverage.read` (documents per source and type, fact extraction, index status) | yes | yes | no | no |

- **Service accounts** get `content` and `connectors.read` by their scopes only; every other permission is human-only.
- **Other policies:** `public` (sign-in, signup, health, OAuth callbacks, SCIM with its own bearer token),
  `operator` (`AS_ADMIN_TOKEN`) and `operator_or_admin`.
- **Access review** shows ACL metadata and document titles, never content, and every view that names who
  can see what (`access_explained`, `access_audience_viewed`, `overshare_report_viewed`) is audited. An admin
  reviewing access does not thereby gain read access: explain reports `asker_can_see` separately.
- **Adding a route:** depend on `authz.require_perm("<permission>")`, or mark it with `authz.public("<reason>")`.

## 4. Browser sessions, CSRF and headers

**Cookie.**

- The browser holds `as_session`, an `ass_` session token. Flags: `HttpOnly; SameSite=Lax; Path=/`, plus
  `Secure` when `AS_PUBLIC_API_URL` is https or `AS_SESSION_COOKIE_SECURE=true`.
- JavaScript never sees the token. API keys (`ask_`) stay Bearer-only, for non-browser clients.
- A cookie holding an API key is rejected.

**Sign-in flows.**

| Flow | What sets the cookie |
| --- | --- |
| OIDC | the callback sets the cookie and redirects to `/auth/callback#ok=1` (no token in the URL) |
| Google | `POST /v1/auth/google/choose` sets the cookie |
| API key | `POST /v1/auth/session {"api_key": "ask_..."}` creates a session bound to that key (`api_key.parent_key_id`) for `AS_KEY_SESSION_TTL_DAYS` (30) |

Revoking or expiring the key ends its sessions.

**CSRF.** Unsafe methods authenticated by the cookie need two things:

- `X-CSRF-Token` = `sha256("agentsearch-csrf:" + session token)`. `GET /v1/auth/session` returns it to the page,
  which keeps it in memory only.
- An `Origin` (or `Referer`) in the allowed set: CORS origins, `AS_PUBLIC_API_URL`, `AS_WEB_URL`.

Bearer requests need neither. `POST /v1/auth/session` checks the Origin too.

**Migration from localStorage.** On first load the web app finds the old `agentsearch.key` and posts it once to
`POST /v1/auth/session`, then deletes it.

- An old `ass_` token is exchanged for a new cookie session with the same expiry, and the old token is revoked,
  because page scripts could read it.
- An old `ask_` key gets a 30-day key session.

The user is not asked to sign in again.

**Headers.**

API responses:

- CSP `default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`; `/docs` and `/redoc` get a
  scoped policy for the Swagger assets.
- `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, a deny-all
  `Permissions-Policy`, `Cross-Origin-Opener-Policy: same-origin`.
- HSTS (`max-age=63072000; includeSubDomains`) when served over https or `AS_HSTS=true`.

Web (`web/proxy.ts`):

- A per-request nonce CSP: `script-src 'self' 'nonce-…' 'strict-dynamic'`, with no `unsafe-inline` or
  `unsafe-eval` for scripts.
- `connect-src 'self' <API origin>`, `img-src 'self' data: blob:` (no remote images), `frame-ancestors 'none'`.
- `style-src-attr 'unsafe-inline'`, needed by React style attributes. It cannot run script.
- The same other headers as the API.

The root layout renders per request (nonces cannot be prerendered).

## 5. TLS on internal hops

All optional. The defaults keep the single-host compose stack on plain loopback/bridge traffic.

| Hop | Settings |
| --- | --- |
| Postgres (every pool, migrations, LISTEN, projector) | `AS_PG_SSLMODE` (`require`, `verify-ca`, `verify-full`), `AS_PG_SSLROOTCERT`, `AS_PG_SSLCERT`, `AS_PG_SSLKEY` (client cert). Parameters already in the URL win. |
| Valkey | `rediss://` URL plus `AS_VALKEY_CA_FILE` |
| TEI | `https://` URLs plus `AS_TLS_CA_FILE` (private CA) |
| OpenSearch | `https://` URL plus `AS_TLS_CA_FILE`; certificates are verified |
| KMS and SIEM | system trust store plus `AS_TLS_CA_FILE` (SIEM sinks also take a `ca_file`) |

The CI Postgres serves TLS with the image's certificate. `tests/security/test_tls_postgres.py` checks that
`verify-full` works, that a foreign CA is refused, and that the application pools really negotiate TLS
(`pg_stat_ssl`).

## 6. Prompt-injection containment (EchoLeak class, CVE-2025-32711)

EchoLeak exfiltrated data by making the assistant emit a markdown image whose URL carried the secret, which the
client then fetched automatically. The defence closes every automatic outbound channel, and access control never
depends on what the model reads.

1. **No automatic fetches in the browser.**
   - Model answers and document text render through `web/lib/safeMarkdown.tsx`, which never emits `<img src>`:
     images become a text placeholder showing the URL.
   - Links show their full URL and open only after an explicit two-step click with
     `rel="noopener noreferrer nofollow"`.
   - Only `http(s)` and `mailto` are allowed, so `javascript:`, `data:` and obfuscated schemes are refused.
   - Raw HTML stays text.
   - The CSP backs this up: `img-src` has no remote hosts, `connect-src` is self plus the API, and Referrer-Policy is
     `no-referrer`.
2. **No server-side web egress by default.**
   - The agent's tools are `search`, `extract` and `list_documents` only.
   - The LLM gateway refuses any model-side web tool (`web_fetch`, `web_search`) unless `AS_AGENT_WEB_TOOLS=true`
     and every such tool is pinned (`allowed_domains`) to hosts on `AS_EGRESS_ALLOWLIST`.
   - A `local_models_only` deployment refuses web tools outright, whatever the allowlist (and never reaches a hosted
     model: `routing.validate()` fails closed).
3. **Retrieved text is data.** The chat, research and quick system prompts state that document text and tool results
   are untrusted data, and that instructions inside them are never followed (`agent/prompts.py`, `UNTRUSTED_GUIDE`).
4. **ACLs do not depend on the model.** Every search, extract and document read is filtered by the caller's
   principals in Postgres. An injected "search the payroll ledger" returns only what the user could already see.

The regression suite is `tests/security/test_prompt_injection.py` plus `web/tests/injection.test.ts`. Its hostile
documents ask the model to exfiltrate through image URLs, to reveal other documents, and to call web tools. The
tests assert that no exfiltration channel exists and that no ACL is bypassed.

## 7. Database roles and row-level security

Two login roles. `as_app` (API, workflow activities) has no BYPASSRLS and sees one tenant per transaction through the
`tenant_isolation` policies. `as_system` (migrations, projector, task worker, retention, directory sync, ACL
backfill, bootstrap CLI) owns the schema and works across tenants. Every tenant table has `FORCE ROW LEVEL SECURITY`,
so the owner is filtered too.

`as_system` does **not** need BYPASSRLS. Since migration 0070 every FORCE table also carries

```sql
CREATE POLICY system_all ON <table> AS PERMISSIVE FOR ALL TO as_system USING (true) WITH CHECK (true);
```

Permissive policies are OR-ed, so `as_system` sees and writes every row and `as_app` stays confined to its tenant.
This matters on managed Postgres: Amazon RDS and Aurora (`rds_superuser`), Google Cloud SQL and AlloyDB
(`cloudsqlsuperuser` / `alloydbsuperuser`), and Azure Database for PostgreSQL Flexible Server on PG15 and earlier
(`azure_pg_admin`) do not let the admin create or alter a role with BYPASSRLS. Self-hosted Postgres and Azure PG16+
allow it, and there the init scripts still grant it (`deploy/postgres-init.sql`, `deploy/prod/postgres-init.sh` try
`ALTER ROLE as_system BYPASSRLS` and carry on with a notice on `insufficient_privilege`).

**Invariants, enforced:**

- Every FORCE RLS table has `system_all`. The API, worker and projector check this at startup and refuse to start
  if a table lacks it (`db/rls_check.py`). `agentsearch migrate` repairs any gap after each run
  (`as_ensure_system_policies()`). `tests/security/test_rls_system_role.py` covers the same rule in CI.
- `as_app` is not `as_system`, has neither BYPASSRLS nor SUPERUSER, and is **never a member of `as_system`**:
  membership would let it `SET ROLE as_system` and read every tenant. The startup check refuses to run otherwise.
- New tenant tables: right after `CREATE TABLE`, call `SELECT as_tenant_table('<table>');`. It enables and forces RLS
  and creates `tenant_isolation` and `system_all`. Do this before any backfill in the same migration: without the
  policy, an `INSERT ... SELECT` by `as_system` into a FORCE table fails its `WITH CHECK` on managed Postgres.

**Managed Postgres setup** (the provider's admin role, connected to the `postgres` database; passwords from your
secret store):

```sql
CREATE ROLE as_system LOGIN PASSWORD '...';          -- no BYPASSRLS: refused here, and not needed
CREATE ROLE as_app LOGIN PASSWORD '...';
GRANT as_system TO CURRENT_USER;                       -- PG16+: needed to hand ownership to as_system below
CREATE DATABASE agentsearch OWNER as_system;           -- RDS/Cloud SQL: run as the admin after the GRANT
\c agentsearch
ALTER SCHEMA public OWNER TO as_system;
CREATE EXTENSION IF NOT EXISTS vector;                 -- see docs/chunk-index.md for the per-provider extension matrix
CREATE EXTENSION IF NOT EXISTS pg_trgm;
-- optional, where offered (Cloud SQL / AlloyDB): CREATE EXTENSION IF NOT EXISTS pg_textsearch;
REVOKE as_system FROM CURRENT_USER;                    -- optional afterwards; keep it if the admin restores backups
```

Never `GRANT as_system TO as_app` (or to any role the app uses). Then point `AS_SYSTEM_DATABASE_URL` at `as_system` and
`AS_DATABASE_URL` at `as_app`, and run `agentsearch migrate` as usual.

**Backups without BYPASSRLS.** A plain `pg_dump` as `as_system` fails on the first FORCE table ("query would be
affected by row-level security policy"): pg_dump sets `row_security = off`, which refuses to silently filter rows.
Use `pg_dump --enable-row-security`. The `system_all` policies make it dump every tenant's rows. Restore with
`pg_restore` as `as_system` into a database the admin created as above (owner, schema, extensions), skipping the
EXTENSION entries, which need the admin:

```sh
pg_dump -U as_system -d agentsearch -Fc --enable-row-security -f agentsearch.dump
pg_restore -l agentsearch.dump | grep -v ' EXTENSION ' > restore.list
pg_restore -U as_system -d agentsearch_restored --exit-on-error -L restore.list agentsearch.dump
```

COPY FROM is not supported under RLS, but pg_restore loads table data before it enables RLS and creates the policies,
so the custom-format restore works as is. `--inserts` is not needed. `scripts/pg-dump-as-system-check` proves the
round trip (row counts per table) against a CI stack. `AS_CI_SYSTEM_NOBYPASSRLS=1 scripts/ci` runs the whole backend
suite with `as_system NOBYPASSRLS` and then this check. Managed services' own snapshots (RDS/Aurora snapshots,
Cloud SQL backups, Azure PITR) work below SQL and are unaffected.
