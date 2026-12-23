# Data lifecycle: erasure and retention

Code: `backend/src/agentsearch/lifecycle/`; migration 0045; tests
`backend/tests/integration/test_lifecycle.py`.

## Store inventory and the purge registry

Every store that can hold document- or user-derived data registers a purge handler and a verify query in
`lifecycle/registry.py`. The erasure task runs them in order; each is idempotent and returns a count.

| Order | Store | Document erasure | User erasure |
|---|---|---|---|
| 5 | `valkey_run_streams` (stream) | live event streams (24 h TTL) of runs that saw it: deleted | streams of the user's runs |
| 10 | `runs` | runs that retrieved, cited or showed it: every answer field withdrawn (`{"redacted": true, "reason": "source_erased"}`), its citations become tombstones keeping the `[Sn]` id, its excerpts leave every event, answer deltas emptied, the run task's checkpoint and result dropped; `run_retrieval`, `verification` rows deleted | the user's runs (events, retrievals, tasks, verification) and chat sessions deleted |
| 20 | `monitor_event` / `monitors` | matches deleted | the user's monitors and their matches deleted |
| 25 | `access_log` (audit) | redacted in place: the id in `doc_ids` becomes `erased:<sha256>` | `query` removed, `actor_email`/`actor_label` become `erased:<sha256(email)>`; actor id, action, time, run and document refs stay |
| 30 | `tasks` | payloads, results, checkpoints naming it scrubbed | (run tasks go with the runs) |
| 35 | `connector_state` / `budgets` / `connector_handoffs` | connector checkpoint entries, `connector_skip`, `sync_run` errors and skips | user budget and reservations deleted; handoff requester pseudonymised |
| 40 | `object_store` (blob) | raw text copies `docs/<t>/<doc>/`, its lines in staged batches | |
| 50 | `opensearch` (index) | index documents, when OpenSearch is configured | |
| 60 | `document` | `document`, `document_acl`, `document_version` (text), `chunk`, `chunk_index`, `outbox`, `index_state` | |
| 70 | `account` | | API keys and sessions, group memberships, `app_user`, the local identity-graph principal |
| 45 | `access.probe_document` / `access.probe_user` | access probes on the document deleted | probes naming the user deleted |
| 80 | `acl_caches` (cache) | | in-process ACL set cache entries (others expire in 60 s or with the identity epoch) |

A schema-introspection test fails when a table with a document column (`doc_id`, `doc_ids`, `document_id`,
`source_doc_id`) or a user column (`user_id`, `actor_user_id`, `requester_user_id`, `owner_user_id`, `email`,
`user_email`, `actor_email`, `requester_email`) is neither covered by a store nor exempted with a reason in
`registry.EXEMPT`. New tables (the fact layer's `fact`, `mention`, aliases) register in their own module and add it to
`registry.MODULES`; `registry.table_store("fact", "fact")` covers a plain table keyed by `doc_id`.

Also handled: OpenSearch's query-insights plugin (on by default in 3.x) copied search bodies, with users' query text
and principals, into `top_queries-*` indices; setup now turns it off (`index/mappings.py`).

Not reachable, stated in every receipt: database backups (aged out by their own retention; whole-tenant erasure is
crypto-shredding), copies outside the deployment (webhook receivers of monitors, audit rows already shipped to the SIEM before
they were redacted, the source system, the LLM provider under its contract, browser caches), and dead tuples until autovacuum.

## Erasure

**Phase 1** (in the request's transaction): a document is marked deleted and loses its ACL rows (nobody can read it
from then on); a user loses every key and session and their live runs are asked to stop. It writes the
`erasure_request` (`due_at` = now + `AS_ERASURE_SLA_HOURS`, 24 h), a tombstone for a document, and a task `erasure`.

**Phase 2** (task `erasure`, queue `system`): the stores in order, the finished ones saved in the task checkpoint, so
a task whose worker died resumes with the next store. A live run or sync that still holds the subject defers the
store (`NotYet`: retried with backoff, up to 60 attempts). Then every verify query must return 0, or the attempt
fails and is retried. On success the receipt is written and the request's clear `subject` is set to NULL.

Sources of requests: `source_deleted` (a sync reports the item gone; purged after the grace
`AS_ERASURE_SOURCE_DELETE_GRACE_HOURS`, 1 h, or the `deleted_documents` policy), `admin_request` (API, no grace),
`retention` (unseen documents), `subject_request` (user erasure).

**Tombstones** (`erasure_tombstone`, keyed by sha256 of connector and source id, never the id):
- while a request is scheduled or running, the writer drops every record of the item, except that the source
  re-creating it during a `source_deleted` grace cancels that request;
- after an `admin_request` erasure the tombstone stays: a record with the same content hash is dropped (re-sync does
  not resurrect it), a record with different content (the source re-created or changed the item) is ingested and
  lifts the tombstone; an admin can lift it (`DELETE /v1/tenant/erasure-tombstones`);
- after `source_deleted` and `retention` erasures it is removed: if the source re-creates the item, it comes back.

The connector's own checkpoint (e.g. the files connector's list of paths it has seen) re-learns the path of an item
the source still has on the next sync; it holds no content.

**Receipt** (`erasure_request.receipt`, `receipt_digest`):

```
{version: 1, request_id, tenant_id, kind, reason, subject_key, requested_by,
 requested_at, due_at, started_at, completed_at, within_sla,
 stores: [{store, kind, tables, purged, at, remaining}], purged_total, not_covered: [...]}
```

`subject_key` is sha256(`tenant|document:<doc id>` or `tenant|user:<user id>`): the receipt does not name the
subject, but whoever knows the id can match it. `receipt_digest` is sha256 of the receipt's canonical JSON (sorted
keys, no whitespace). `POST /v1/tenant/erasure-requests/{id}/verify {"subject_id": ...}` recomputes the digest and,
for a matching subject, re-runs every store's check.

## Retention

Task `retention`, hourly (schedule `lifecycle-retention`). Policies in `retention_policy`, per tenant and optionally
per connector (connector > tenant > deployment default); `days` NULL keeps forever.

| Kind | Default | Effect |
|---|---|---|
| `runs` | `AS_RETENTION_RUN_DAYS` 90 | runs older: deleted with events, retrievals, tasks; then empty chat sessions |
| `superseded_versions` | `AS_RETENTION_SUPERSEDED_DAYS` 30 | versions superseded longer ago: row, text and blob deleted |
| `deleted_documents` | grace 1 h | delay before a source deletion is purged |
| `unseen_documents` | off | a connector with no completed sync for N days (broken, revoked, paused): its documents are erased |
| `legal_hold` | none | nothing automatic is deleted for the tenant / connector; explicit admin and subject erasures still run |

Each pass also files a `source_deleted` erasure for any soft-deleted document without one (documents deleted before
this feature, or released from a hold), releases erasures whose grace ended, re-files erasures whose task ended without
completing them, and deletes staged batches of connectors with no live sync (any older than
`AS_STAGING_ORPHAN_HOURS`, 24 h, regardless). Access-log retention stays the daily `audit_retention` job (365 days).

**Raw copies are off by default**: no `docs/` text blobs (`AS_DOC_TEXT_BLOBS=false`; the text is in
`document_version.text`), and each staged sync batch is deleted once processed (`AS_KEEP_SYNC_BATCHES=false`). With
either on, erasure still reaches them, and a kept batch drops the records a tombstone rejected.

## API and commands

Permissions (docs/security.md section 3): reading requests, receipts and policies (`GET`, and `POST .../verify`)
needs `erasure.read` (admin, security_admin, auditor); everything else needs `erasure.manage` (admin).

`POST /v1/tenant/erasure-requests/documents {doc_id}`, `POST /v1/tenant/erasure-requests/users {user_id}`,
`GET /v1/tenant/erasure-requests[?state&kind]`, `GET /v1/tenant/erasure-requests/{id}`,
`POST /v1/tenant/erasure-requests/{id}/verify`, `DELETE /v1/tenant/erasure-tombstones {connector_id, source_id}`,
`GET|PUT|DELETE /v1/tenant/retention`, `GET /v1/tenant/erasure-tombstones` (hashes, connector, state; erasure.read).
The UI is the admin console's Erasure & retention page.

`agentsearch lifecycle status` (counts only), `retention [--tenant]`, `clean-raw [--apply]`, `scan <string>`.
Alert `erasure_overdue:<tenant>` fires when a request passes its `due_at`.

Audit events `erasure_requested` (actor: the admin, or system for source deletions and retention),
`erasure_completed` (system), `retention_changed`, `legal_hold_changed` are written with `audit.record` in the
same transaction as the change (`lifecycle/events.py`). Audit rows are only redacted in their payload columns
(`lifecycle/audit_redact.py`), with `redaction_reason` `erasure:<request id>` (document) or `dsar:<request id>`
(user); the 0051 trigger sets `redacted_at` and the hash chain still verifies (docs/security.md section 2).

## Gate

`test_document_erasure_gate` and `test_user_erasure_gate`: a canary string in a document's path, title and text (or in
a user's questions, searches, monitor, session title and name) reaches every store (sync with raw copies on, both
index backends, monitor match, searches, a chat run that cites it, audit rows); after the request and the SLA
(lifecycle clock advanced 24 h) a blind scan of every table (`row::text`), every Valkey key, every OpenSearch index and
the whole object store finds it nowhere, and every registered verify query returns 0.

## Rollout on an existing install

1. Before upgrading, preview: `agentsearch lifecycle status` (after migrating 0045). It counts open erasures,
   soft-deleted documents without an erasure (each will be purged one grace period after the first retention pass),
   runs past the run retention (default 90 days: **chat history older than 90 days is deleted**; set
   a larger `AS_RETENTION_RUN_DAYS`, or a tenant `runs` policy with `days: null` to keep it), superseded versions past 30
   days, and raw text blobs / staged batches.
2. Decide the policies (env defaults or per-tenant `PUT /v1/tenant/retention`) before the worker starts the hourly
   pass.
3. Raw copies: new writes stop at once (defaults). Existing ones: `agentsearch index backfill` (copies blob-only
   texts into Postgres), then `agentsearch lifecycle clean-raw` (preview), then `--apply`: deletes text blobs whose
   text is in Postgres and staged batches of connectors without a live sync, and clears `raw_ref`.
