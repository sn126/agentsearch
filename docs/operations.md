# Operating agentsearch

Day-2 operations for the two installs described in [install.md](install.md): a single Linux host with docker compose,
and Kubernetes with the Helm chart. The security design is in [security.md](security.md), erasure and retention in
[data-lifecycle.md](data-lifecycle.md).

## Single host: layout and shorthand

| What | Where |
|---|---|
| Code | `/opt/agentsearch` (a copy of the source tree; the systemd units and scripts expect this path) |
| Settings and secrets | `/etc/agentsearch/agentsearch.env` (root, mode 600; template `deploy/prod/agentsearch.env.example`) and the key-encryption key `/etc/agentsearch/kek.json` (owner uid 10001, mode 0400) |
| Data | `/var/lib/agentsearch/{postgres,models,hf,objects,sources,backups}` |
| Ports | web `127.0.0.1:8120`, API `127.0.0.1:8121`; put your TLS reverse proxy in front, or use the `edge` profile |
| Units | `agentsearch.service` starts the stack; `agentsearch-backup.timer` runs the nightly backup |

`COMPOSE_FILE` in the env file selects the compose files (add an overlay of your own there); the unit and the backup
scripts use it too. The commands below use:

```sh
dc() { sudo docker compose --env-file /etc/agentsearch/agentsearch.env "$@"; }   # files: COMPOSE_FILE in the env file
OP() { sudo grep '^AS_ADMIN_TOKEN=' /etc/agentsearch/agentsearch.env | cut -d= -f2-; }   # never echo it
api() { curl -s -H "Authorization: Bearer $(OP)" -H 'content-type: application/json' "http://127.0.0.1:8121$@"; }
```

### Systemd units

```sh
sudo cp deploy/prod/agentsearch.service deploy/prod/agentsearch-backup.service deploy/prod/agentsearch-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now agentsearch.service agentsearch-backup.timer
```

### Building the images yourself

Without the offline bundle, build from the source tree:

```sh
docker build -t agentsearch-postgres:17 deploy/postgres
docker build -f deploy/prod/backend.Dockerfile -t agentsearch-backend:<version> .
docker build -f deploy/prod/web.Dockerfile -t agentsearch-web:<version> .
```

Set `AS_IMAGE_TAG=<version>`. The model weights then come from the Hugging Face hub on first start: set
`AS_TEI_HF_OFFLINE=0`, `AS_EMBED_MODEL=BAAI/bge-small-en-v1.5` and
`AS_RERANK_FAST_MODEL=cross-encoder/ms-marco-MiniLM-L-6-v2`.

## Upgrade (single host)

1. Back up: `sudo systemctl start agentsearch-backup.service`, then check `journalctl -u agentsearch-backup -n 5`.
2. Put the new source tree in place and load or build the new images. Keep the old tree and the old image tags: they
   are the rollback.
3. Set `AS_IMAGE_TAG=<new>` and migrate: `dc run --rm --no-deps api python -m agentsearch.cli migrate`. Migrations are
   forward-only SQL and expand-only, so the old code still runs on the new schema.
4. `sudo systemctl restart agentsearch`, then check `dc ps`, `curl -s 127.0.0.1:8121/healthz` and one search.
5. Rollback: set the old `AS_IMAGE_TAG`, put the old tree back and restart.

## Backup and restore (single host)

A backup (`/var/lib/agentsearch/backups/<YYYY-MM-DD>/`, root only) holds the database dump, the object store, the
files-connector folders, row counts and checksums, and a copy of the keys. **Keep the keys apart from the dumps** when
you copy backups off the host. OpenSearch, Valkey and the model cache are not backed up: they are rebuilt.

- Run one now: `sudo systemctl start agentsearch-backup.service`.
- **Restore test (monthly):** `sudo /opt/agentsearch/deploy/prod/restore.sh <backup-dir> --scratch` restores into a
  scratch database, compares every table's row count and drops it. Exit status 0 means they match.
- **Real restore:** `sudo /opt/agentsearch/deploy/prod/restore.sh <backup-dir> --live`. It stops the services, recreates
  the database, moves the current files aside, and re-queues every document for the search index. Writes made since
  the backup are lost, and API keys revoked since then come back: revoke them again (see "Leaked tenant key").
- The scripts dump and restore as the `postgres` superuser. On managed Postgres, dump as `as_system` with
  `pg_dump --enable-row-security` ([security.md section 7](security.md#7-database-roles-and-row-level-security)).
- Copy backups to another machine. A backup on the same disk does not survive the disk.

## Backup and restore (Kubernetes)

For Helm installs ([install.md](install.md)). Scripts in `deploy/backup/`, run from an admin workstation with `kubectl`
access to the namespace.

What to back up, and where it must live:

| Item | How | Custody |
|---|---|---|
| Database | `deploy/backup/k8s-backup.sh -n <ns> -r <release> -o <dir>`: `pg_dump -Fc` in the bundled postgres pod, row counts, the shared data volume (`objects/`, `sources/`) as `files.tar.gz`, a manifest (chart, images, newest migration) and SHA256SUMS. External Postgres: the provider's backups/PITR, or `AS_BACKUP_DB_URL=<as_system URL>` with a local `pg_dump` ≥ 17 | Backup store |
| KEK (local keyset) | the KEK Secret, in your secret store's own backup; or `--kek-out <dir>` writes `<backup>-kek.json` (mode 600) to a **different** location. Each backup records the KEK's SHA-256 fingerprint (`kek.sha256`), never the key | Separate from the dumps: different store, different people |
| KEK (KMS URI) | nothing to copy: keep the KMS key's deletion protection and its own backup policy on | KMS |
| OpenSearch | not backed up: rebuilt from Postgres (the restore re-queues every document) | n/a |
| Valkey, model weights | not backed up: caches; weights are in the bundle's models image | n/a |

- **Restore test (monthly):** `deploy/backup/k8s-restore.sh -n <ns> -r <release> <backup-dir> --scratch` restores
  into a scratch database next to the live one, compares every table's row count with the backup's, and drops it.
  Exit 0 means the backup restores and matches.
- **Real restore:** `k8s-restore.sh -n <ns> -r <release> <backup-dir> --live [--kek-file <kek.json>]`. It checks the
  KEK fingerprint against the release's KEK Secret (warns, never changes it), stops the worker, restores the files
  through the api pod, scales api, gateway, projector and web to 0, recreates the database from the dump, checks
  row counts, re-queues OpenSearch projection when configured, and scales everything back. Writes since the backup
  are lost; API keys and sessions revoked since then come back (re-revoke them).
- A KEK mismatch after restore means stored connector and SSO secrets do not decrypt: put the backed-up
  `kek.json` back into the KEK Secret (`kubectl create secret generic <name> --from-file=kek.json --dry-run=client
  -o yaml | kubectl apply -f -`) and restart api and worker.

## Upgrade (Kubernetes)

1. Back up (`k8s-backup.sh`) and run a scratch restore of that backup.
2. Verify the new bundle (docs/install.md §1.1), push its images (`hauler store copy`).
3. `helm upgrade <release> agentsearch-<new>.tgz -n <ns> -f <same values files>`. The pre-upgrade hook Job runs
   the migrations first; new pods wait for them in their init container, old pods keep serving (migrations are
   expand-only). A failed migration fails the upgrade and leaves the Job for `kubectl logs job/<release>-agentsearch-migrate`.
4. Verify: pods ready, `/healthz`, one search, `agentsearch index status`.
5. Rollback: `helm rollback <release> <revision>` (old images on the new schema: expand-only). If a migration
   itself was destructive, restore the pre-upgrade backup with `k8s-restore.sh --live` instead.

## Rotating secrets (single host)

Edit `/etc/agentsearch/agentsearch.env` with `sudoedit`; never paste a secret into a chat or a log.

- **Model provider key:** create a new key, replace the line, `dc up -d gateway` (only the gateway holds it), check
  with one question, then revoke the old key.
- **Operator token (`AS_ADMIN_TOKEN`):** replace it (`openssl rand -hex 32`), then `dc up -d api`.
- **Gateway internal token (`AS_GATEWAY_INTERNAL_TOKEN`):** replace it, then `dc up -d gateway api worker projector`.
- **Key-encryption key:** `dc run --rm --user 0 -v /etc/agentsearch:/etc/agentsearch api python -m agentsearch.cli keys
  kek-rotate --file /etc/agentsearch/kek.json`, `dc up -d api worker`, `dc exec api python -m agentsearch.cli keys
  rewrap --force`, then `... keys kek-drop-old --file /etc/agentsearch/kek.json` and `dc up -d api worker` again. Back
  the file up after any change: without it, stored connector and SSO secrets cannot be decrypted. Per-tenant data
  keys: `keys rotate-dek`, `secrets reencrypt`, `keys drop-old-deks` ([security.md](security.md) section 1).
- **Database role passwords:** `ALTER ROLE ... PASSWORD` in Postgres, update the env file, `dc up -d`.

## Leaked tenant key

1. Find the tenant: `api /v1/operator/tenants` (workspace name to id).
2. Revoke: one key by its prefix (the first 8 characters, shown in the tenant's key list):
   `api /v1/operator/tenants/<id>/revoke-keys -X POST -d '{"prefix":"ask_abcd"}'`; all of one user's keys and
   sessions: `-d '{"user_id":"<uuid>"}'`; **everything** in the tenant: `-d '{}'` (kinds `key` and `session`). The
   response says how many were revoked; revoked keys get 401 at once.
3. If abuse is ongoing, suspend the workspace: `api /v1/operator/tenants/<id> -X PATCH -d '{"status":"suspended"}'`
   (all its keys stop working; set `"active"` to undo), and lower its budget (`"budget_usd"`).
4. Check what the key did: the tenant admin's access log (`GET /v1/tenant/audit?since=...`, filter by `key_id`), and
   spend: `api /v1/operator/usage`.
5. Tell the workspace admin; their users mint new keys under Settings.

## Logs

- One container: `dc logs --since 1h api`. Alerts: search the worker's log for `agentsearch.alerts`.
- Every API response carries `X-Request-Id`; search the api log for it. Unhandled errors log `unhandled error` with a
  traceback.
- Status of everything: `dc ps` and `api /v1/operator/status`.

## Background work: the task queue

Chat and research runs, connector syncs and the scheduled jobs (run reaper every 2 minutes, alerts every 5,
access-log retention daily) are rows in the Postgres tables `task` and `task_schedule`
(`backend/src/agentsearch/tasks`). The `worker` container claims them; more worker replicas add capacity, and
`AS_WORKER_QUEUES` (default `agent:16,ingest:2,system:2`) sets the slots per queue.

- A worker holds each task with a lease (`AS_TASK_LEASE_S`, 30 s) that it renews while running. If the worker
  dies, the task is picked up again about one lease later and resumes from its checkpoint: a run from its last
  completed tool step, a sync after its last indexed batch. After 3 lost attempts a run is closed as `abandoned`.
- A run past its deadline (the tier's wall-clock budget) is finalized as `timed_out` with its partial answer and
  its budget released, whether or not its worker is alive.
- `dc stop worker` / a restart gives running tasks 20 s, then hands them back to be resumed.
- Look at it (`dc exec postgres psql -U postgres agentsearch`):
  `SELECT queue, state, count(*) FROM task WHERE created_at > now() - interval '1 day' GROUP BY 1, 2;`
  `SELECT kind, error, finished_at FROM task WHERE state IN ('failed', 'timed_out') ORDER BY finished_at DESC LIMIT 20;`
  `SELECT id, cron, paused, next_fire_at, last_fired_at FROM task_schedule ORDER BY id;`
- The status endpoint's `tasks` component is `ok` unless a queue has had claimable work for over 2 minutes
  (`stalled: agent 3 waiting 240s`): the worker is down, or saturated.
- Finished task rows are deleted after `AS_TASK_RETENTION_DAYS` (14).
- Data lifecycle ([data-lifecycle.md](data-lifecycle.md)): task kinds `erasure` (one per erasure request) and `retention` (hourly,
  schedule `lifecycle-retention`). `agentsearch lifecycle status` shows open and overdue erasures and what the next
  retention pass and `agentsearch lifecycle clean-raw` would delete (counts only).

## Alerts

The worker evaluates the rules every 5 minutes (schedule `alerts`). Each alert is sent once when it
starts firing and once when it resolves: always to the journal (logger `agentsearch.alerts`), and to
`AS_ALERT_WEBHOOK_URL` when set (JSON with a Slack-compatible `text`). `api /v1/operator/status` lists what is firing
now plus live component health. If `last_evaluated_at` there is older than 10 minutes, the evaluator itself is not
running: check the worker (`dc logs worker`; component `tasks` in the status endpoint).

| Rule (key) | Fires when | What to do |
|---|---|---|
| `sync_failed:<connector>` | a connector sync failed in the last hour | `GET /v1/connectors` as the tenant admin shows the run's `error`. `root_not_allowed`: the folder moved or the operator approval changed. Drive errors: credentials. Resolves an hour after the last failure, or when a sync succeeds and the window passes |
| `projector_lag` | oldest unprojected outbox row is older than 5 minutes | `dc logs projector`; check OpenSearch (`component_down:opensearch`) and the TEI servers; `dc restart projector`. Search results are stale meanwhile, permissions are still checked against Postgres |
| `error_rate` | API 5xx above 5% of at least 20 requests in 15 minutes | `dc logs api` for `unhandled error`; check postgres, valkey, tasks in the status endpoint; roll back a fresh upgrade |
| `tenant_budget:<tenant>` | a workspace has spent over 90% of its monthly budget | Tell the workspace admin; raise it with `PATCH /v1/operator/tenants/<id>` `{"budget_usd": ...}` if agreed. At 100% their runs get 402 |
| `spend_total` | deployment LLM spend this month exceeds `AS_ALERT_SPEND_USD` (default $50) | `api /v1/operator/usage` to see who; lower budgets or suspend; compare with the provider's console |
| `component_down:<name>` | OpenSearch red or unreachable, or a TEI server's `/health` not 200 | `dc ps`, `dc logs <name>`, `dc restart <name>`. After a reboot TEI needs a minute to load models. OOM: `sudo docker inspect <container> --format '{{.State.OOMKilled}}'`, then raise its `mem_limit` |
| `erasure_overdue:<tenant>` | an erasure request is past its SLA (`AS_ERASURE_SLA_HOURS`, 24 h) and not completed | `agentsearch lifecycle status`; `GET /v1/tenant/erasure-requests?state=running` (its `error` says what it waits for: a live run or sync, or a store whose check failed). The hourly retention pass re-files erasures whose task ended; see [data-lifecycle.md](data-lifecycle.md) |
| `alerts_rule_error:<rule>` | a rule could not be evaluated (usually postgres down) | Fix the dependency; its other alerts neither fire nor resolve meanwhile |

There is no paging: someone has to read the webhook channel or the journal. Until a webhook is set, alerts are only
in the journal and the status endpoint.

## Serving under a path prefix

The product can share a host with other pages, for example `https://example.com/agentsearch`. The reverse proxy passes
paths on unchanged and the app serves the prefix itself:

| Side | Setting | When it applies |
|---|---|---|
| API | the path of `AS_PUBLIC_URL` (`https://example.com/agentsearch`) | at start; `/agentsearch/v1/...` and plain `/v1/...` both answer |
| Web | `AS_WEB_BASE_PATH=/agentsearch`, a build argument of `deploy/prod/web.Dockerfile` | **fixed in the image**: changing it means rebuilding |

Both must name the same path. Route by path at the proxy, first match wins, before the site's own rule:

```yaml
- hostname: example.com
  path: ^/agentsearch/(v1(/.*)?|scim/.*|llms\.txt|docs(/.*)?|openapi\.json|healthz)$
  service: http://127.0.0.1:8121
- hostname: example.com
  path: ^/agentsearch(/.*)?$
  service: http://127.0.0.1:8120
```

`scripts/smoke-base-path` builds the prefixed web image and checks it against exactly these rules. The proxy must not
cache these pages or inject scripts into them: responses are per user, and the nonce-based content policy blocks
injected scripts.

Browsers isolate by origin, not by path. Any script on another page of the same host can call the API as the
signed-in user, and the cookie's `Path` is not a security boundary. Use a hostname of its own unless you trust
everything else served there.
