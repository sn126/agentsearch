# Administration

Workspaces and members, connectors and budgets, the access log and service accounts, and single sign-on. Settings are
`AS_*` environment variables (`backend/src/agentsearch/config.py` lists them all). A new workspace's admin can follow
[pilot-setup.md](pilot-setup.md).

## Onboarding a tenant

Set `AS_ADMIN_TOKEN` (operator bearer token; unset means `/v1/operator/*` returns 404)
and optionally `AS_SIGNUP_MODE=invite|closed` (default `invite`) and `AS_DEFAULT_TENANT_BUDGET_USD` (default 10, the
monthly limit of every tenant without an explicit budget).

```sh
# operator: mint an invite (code shown once), list tenants, change a budget or suspend
curl -s -X POST localhost:8180/v1/operator/invites -H "Authorization: Bearer $AS_ADMIN_TOKEN" \
  -H 'content-type: application/json' -d '{"note":"acme","budget_usd":5,"max_uses":1,"expires_in_days":14}'
curl -s localhost:8180/v1/operator/tenants -H "Authorization: Bearer $AS_ADMIN_TOKEN"
curl -s -X PATCH localhost:8180/v1/operator/tenants/<id> -H "Authorization: Bearer $AS_ADMIN_TOKEN" \
  -H 'content-type: application/json' -d '{"budget_usd":20,"status":"active"}'
# operator: approve an extra directory for the tenant's files connectors, and see spend
curl -s -X PATCH localhost:8180/v1/operator/tenants/<id> -H "Authorization: Bearer $AS_ADMIN_TOKEN" \
  -H 'content-type: application/json' -d '{"allowed_file_roots":["/srv/shared-docs"]}'
curl -s "localhost:8180/v1/operator/usage?period=2026-12" -H "Authorization: Bearer $AS_ADMIN_TOKEN"

# customer: self sign-up (returns the admin API key once)
curl -s -X POST localhost:8180/v1/signup -H 'content-type: application/json' \
  -d '{"invite_code":"inv_...","workspace":"acme","email":"you@acme.test"}'

# tenant admin: add a teammate (key shown once), change groups/role, remove, see workspace budget
curl -s -X POST localhost:8180/v1/tenant/users -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"email":"bob@acme.test","groups":["eng"]}'
curl -s -X PATCH localhost:8180/v1/tenant/users/<id> -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' -d '{"groups":["eng","ops"],"role":"admin"}'
curl -s -X DELETE localhost:8180/v1/tenant/users/<id> -H "Authorization: Bearer $KEY"
curl -s localhost:8180/v1/tenant -H "Authorization: Bearer $KEY"

# any user: own keys (GET/POST /v1/keys, DELETE /v1/keys/<id>)
```

CLI changes (`python -m agentsearch.cli`): `bootstrap` makes the first user of a tenant `admin` (override with
`--role admin|member`); `invite [--budget X] [--uses N] [--days D] [--note ...]` prints a code; `budget --limit X`
now writes `tenant.monthly_budget_usd` and updates the current month's row.

## Connectors, budgets and the API contract

- **Connectors are admin-only.** Any member can list connectors and sync runs; only a tenant admin can create,
  change (`PATCH /v1/connectors/{id}`: name, config, `schedule_cron`, `paused`), delete (`DELETE`, 204, removes the
  documents from search) or sync them (403 `forbidden` otherwise). New connectors sync every 15 minutes
  (`*/15 * * * *`) unless `schedule_cron` is `""` (manual only). `GET /v1/connectors` also returns each connector's
  `last_run`, `next_run_at` and the `files` info (`default_dir`, `allowed_roots`).
- **Files connector roots are operator-approved.** A root must resolve (symlinks followed, strictly) to a directory
  under `<AS_FILES_BASE_DIR>/<workspace>/` (default `.data/sources/<workspace>/`, created on first use) or under a
  root the operator approved with `allowed_file_roots` (above, or `python -m agentsearch.cli roots --tenant T
  --root /abs/dir`). Anything else is 400 `root_not_allowed`. The worker re-checks before every sync (the run fails
  with `root_not_allowed` and keeps its data), and the connector skips symlinks that point outside the root.
- **Budgets.** `GET /v1/budget` shows `effective` (the binding scope) and `affordable_tiers`. Starting a chat message
  or research run with a tier the remaining budget cannot cover returns 402 `budget_exhausted` immediately. Invites
  and operator budgets must be at least `AS_MIN_TENANT_BUDGET_USD` (default 1.0), else 400 `budget_too_low`.
  Failed runs carry `error: {code, message}`.
- **Operator spend** is the sum of run costs per UTC month: `GET /v1/operator/tenants` (`spent_usd_this_month`, with
  the ledger as `budget_spent_usd`) and `GET /v1/operator/usage?period=YYYY-MM` (per tenant and per model). The eval
  harness gives its tenant an explicit budget (`--budget`, default $20) and approves the corpus directory.
- **API contract.** Every error is `{"error": {"code", "message", "details"?}}` (422 `invalid_request`, 404
  `not_found`, 405 `method_not_allowed`). `/docs` has an Authorize button (bearer key; operator routes use the
  operator token). `GET /llms.txt` is the guide for agent clients; `GET /v1` returns name, version and links.

## Access log and service accounts

- **Access log** (`access_log`, per tenant, append-only: the app role can only INSERT and SELECT). Written for every
  search and extract (the documents actually returned after the authoritative ACL check, plus `denied_count`), every
  completed chat or research run (basis and retrieved set), every run read (`GET /v1/runs/{id}`, its events, a chat
  session) and every monitor match, with user, `actor_kind` (`human` or `service`), `key_id` and `request_id`. Rows are
  inserted from a background task, retried once, and logged in full (`audit_write_failed`) if they still fail; the
  request never waits for or fails on the audit insert. Every response has an `X-Request-Id` header (an incoming one
  is kept if it is 1-128 chars of `A-Za-z0-9._:-`).
  Admins read it with `GET /v1/tenant/audit?user_id=&doc_id=&action=&since=&until=&limit=&cursor=` (newest first,
  `next_cursor`) and `GET /v1/tenant/audit.csv`. Retention: a daily schedule (`audit-retention` in `task_schedule`,
  created by the worker at start-up) deletes rows older than `AS_AUDIT_RETENTION_DAYS` (default 365).
- **Service accounts** are non-human users (`kind='service'`, handle `name@service.<workspace>`, never admin) for agents
  and integrations. Admins manage them under `/v1/tenant/service-accounts` (create with `{name, groups, scopes,
  monthly_budget_usd?}`, list with last use and this month's spend from run costs, PATCH, DELETE which revokes the
  keys at once). Keys carry scopes (`search`, `extract`, `research`, `chat`, `monitors`, `connectors:read`, `*`) checked
  on every route (403 `insufficient_scope`); human keys are `*`. They cannot use `/v1/tenant/*` or `/v1/keys`. Their
  monthly budget is the `user:<id>` scope, created lazily each month. Rotate with `POST
  /v1/tenant/service-accounts/{id}/keys`, then revoke the old key with `DELETE /v1/keys/{id}?user_id=`.
  `GET /v1/me` reports `kind` and `scopes`.

## Single sign-on (OIDC)

Each workspace can sign people in through its own OpenID Connect provider
(Okta, Entra ID, Google Workspace, Keycloak, ...) with the authorization-code flow, PKCE (S256), state and nonce. API keys
keep working; there are no local passwords.

Deployment settings (`.env`):

| Setting | Default | Meaning |
|---|---|---|
| `AS_SECRET_KEY` | none | Fernet key that encrypts stored client secrets. Comma-separate several keys to rotate (the first encrypts). Generate one with `python3 -c 'from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())'`. Losing it means re-entering every client secret. |
| `AS_PUBLIC_API_URL` | `http://localhost:8180` | Where browsers reach the API. The redirect URI is `<this>/v1/auth/oidc/callback`. |
| `AS_WEB_URL` | `http://localhost:3000` | The web app. After sign-in the API redirects to `<this>/auth/callback#token=...`. |
| `AS_SESSION_TTL_HOURS` | `12` | Session lifetime. |
| `AS_SSO_ALLOW_HTTP_LOCALHOST` | `true` | Development only: accept `http://localhost` issuers. Set `false` in production (issuers must be https). |

Setting it up for a workspace:

1. At the identity provider, register a web application (confidential, or public with PKCE) with the redirect URI
   `<AS_PUBLIC_API_URL>/v1/auth/oidc/callback`, scopes `openid email profile`, and a groups claim if you want group
   sync.
2. As the workspace admin, open Settings → **Single sign-on**: issuer URL, client id, client secret (write-only; leave it
   blank to keep the stored one), groups claim (default `groups`), allowed email domains (empty means any domain the
   IdP vouches for; set it if the IdP is shared, e.g. Google), then **Test connection** (fetches the discovery document
   and JWKS) and turn it on. Or use the API: `GET/PUT/DELETE /v1/tenant/sso`, `POST /v1/tenant/sso/test`; the operator
   has `GET/PUT/DELETE /v1/operator/tenants/{id}/sso`.
3. People sign in on the sign-in page with **Sign in with SSO** and the workspace name (or a link
   `<AS_WEB_URL>/?workspace=<name>`, also shown in the tab).

What happens at sign-in:
- The ID token is checked against the issuer's JWKS (cached for an hour, refetched once on an unknown `kid`): RS/PS/ES/EdDSA
  only (never `none` or HS*), exact `iss`, `aud` must contain the client id, `azp` must equal it when present, `exp`,
  `iat` (not in the future, at most 10 minutes old) and the `nonce`. state, nonce and the PKCE verifier are kept in
  Valkey for 10 minutes and work once.
- The email claim is required, must be verified when `email_verified` is sent, and must be in an allowed domain. A new
  user is created as a member; the first SSO user of a workspace with no admin becomes admin. Every sign-in replaces
  the user's groups with the groups claim (names as sent). The user is bound to the IdP subject; the same email with a
  different subject at the same issuer is refused (`account_conflict`).
- The API issues a session token `ass_...` (stored as a hash in `api_key` with `kind='session'`, scopes `*`, expires
  after 12 hours) and redirects to the web app with the token in the URL fragment. Expired sessions get 401
  `session_expired`, and the web app asks the user to sign in again. Sessions are listed under Settings → Account →
  Active sessions (`GET /v1/auth/sessions`, `DELETE /v1/auth/sessions/{id}`, `POST /v1/auth/signout`), not with API
  keys. Removing a user ends their sessions at once; group changes at the IdP apply at the next sign-in.
- Each sign-in writes an access-log row with action `sign_in`. Access-log rows now keep a snapshot of the actor's email
  and name (`actor_email`, `actor_label`), so they stay readable after the user is deleted.

Development IdP: `docker compose -f deploy/compose.yaml up -d mock-oidc` starts
[mock-oauth2-server](https://github.com/navikt/mock-oauth2-server) on `:8085`. Any path is an issuer, e.g.
`http://localhost:8085/acme` (use any client id and secret). Its login page takes a username (the subject) and a JSON
claims box, e.g. `{"email": "you@acme.test", "email_verified": true, "groups": ["eng"]}`. The issuer
`http://localhost:8085/wrongaud` always issues tokens for another audience (used by the tests). The integration tests
(`tests/integration/test_iter1_wave_c.py`) run real code flows against it and skip when it is down.
