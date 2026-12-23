#!/bin/bash
# agentsearch restore (run as root). See docs/operations.md, "Backup and restore (single host)".
#
#   restore.sh <backup-dir> --scratch [NAME]   restore the dump into a scratch database (default
#                                              agentsearch_restore_test) of the running stack, compare row
#                                              counts with rowcounts.tsv, then drop it (--keep to keep it).
#   restore.sh <backup-dir> --live             replace the live data: stops web, api, gateway, worker and
#                                              projector; recreates the agentsearch database from the dump;
#                                              puts objects/ and sources/ back (the current ones are moved to
#                                              <dir>.pre-restore-<time>); checks row counts; re-projects every
#                                              document into the chunk index(es); starts the services again.
#
# The backup's kek.json (and, until `secrets reencrypt` has run, AS_SECRET_KEY) must match the live ones: stored
# connector and SSO secrets are encrypted under them. The script only compares and tells you; it never edits them.
set -euo pipefail

ENV_FILE=${AS_ENV_FILE:-/etc/agentsearch/agentsearch.env}
# Compose files: AS_COMPOSE_FILE, else COMPOSE_FILE from the env file (e.g. the base plus your own overlay), else the base.
if [ -n "${AS_COMPOSE_FILE:-}" ]; then export COMPOSE_FILE=$AS_COMPOSE_FILE
elif ! grep -q '^COMPOSE_FILE=' "$ENV_FILE" 2>/dev/null; then export COMPOSE_FILE=/opt/agentsearch/deploy/prod/compose.yaml; fi
DATA=${AS_DATA_DIR:-/var/lib/agentsearch}
APP_SERVICES=(web api gateway worker projector)

usage() { sed -n '2,14p' "$0"; exit 2; }
[ $# -ge 2 ] || usage
SRC=$1; MODE=$2; shift 2
SCRATCH=agentsearch_restore_test; KEEP=0
case "$MODE" in
  --scratch) if [ $# -gt 0 ] && [[ $1 != --* ]]; then SCRATCH=$1; shift; fi ;;
  --live) ;;
  *) usage ;;
esac
[ "${1:-}" = --keep ] && KEEP=1
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
[[ $SCRATCH =~ ^[a-z_][a-z0-9_]*$ ]] && [ "$SCRATCH" != agentsearch ] || { echo "bad scratch name" >&2; exit 2; }
[ -f "$SRC/agentsearch.dump" ] || { echo "$SRC/agentsearch.dump not found" >&2; exit 1; }

compose() { docker compose --env-file "$ENV_FILE" "$@"; }
psql_su() { compose exec -T postgres psql -U postgres -v ON_ERROR_STOP=1 "$@"; }
log() { echo "agentsearch-restore: $*"; }

(cd "$SRC" && sha256sum --quiet -c SHA256SUMS) || { log "checksum mismatch in $SRC"; exit 1; }

if [ -f "$SRC/secret_key.env" ]; then
  if cmp -s "$SRC/secret_key.env" <(grep '^AS_SECRET_KEY=' "$ENV_FILE"); then
    log "AS_SECRET_KEY matches the env file"
  else
    log "WARNING: the backup's AS_SECRET_KEY differs from $ENV_FILE. Stored SSO client secrets will not"
    log "decrypt until you put the backed-up key first in AS_SECRET_KEY (runbook: rotating AS_SECRET_KEY)."
  fi
fi
KEK_FILE=${AS_KEK_FILE:-/etc/agentsearch/kek.json}
if [ -f "$SRC/kek.json" ]; then
  if cmp -s "$SRC/kek.json" "$KEK_FILE"; then
    log "kek.json matches $KEK_FILE"
  else
    log "WARNING: the backup's kek.json differs from $KEK_FILE. Stored secrets will not decrypt until you put"
    log "the backed-up file back (or merge its keys) and restart api and worker (docs/security.md, key rotation)."
  fi
fi

counts() {  # exact row counts of every public table in database $1, as "table<TAB>count" lines
  psql_su -d "$1" -At -F $'\t' <<'SQL'
SELECT format('SELECT %L, count(*) FROM %I.%I', tablename, schemaname, tablename)
FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename
\gexec
SQL
}

compare() {  # compare counts of database $1 with the backup's rowcounts.tsv
  local got; got=$(mktemp)
  counts "$1" > "$got"
  if diff <(sort "$SRC/rowcounts.tsv") <(sort "$got") > /dev/null; then
    log "row counts match for all $(wc -l < "$got") tables"
    rm -f "$got"; return 0
  fi
  log "row counts DIFFER (backup vs restored):"
  diff <(sort "$SRC/rowcounts.tsv") <(sort "$got") || true
  rm -f "$got"; return 1
}

if [ "$MODE" = --scratch ]; then
  log "restoring into scratch database $SCRATCH"
  psql_su -d postgres -c "DROP DATABASE IF EXISTS $SCRATCH WITH (FORCE)" -c "CREATE DATABASE $SCRATCH OWNER as_system"
  compose exec -T postgres pg_restore -U postgres -d "$SCRATCH" --exit-on-error < "$SRC/agentsearch.dump"
  rc=0; compare "$SCRATCH" || rc=1
  if [ "$KEEP" = 1 ]; then log "kept $SCRATCH"; else psql_su -d postgres -c "DROP DATABASE $SCRATCH WITH (FORCE)" > /dev/null; log "dropped $SCRATCH"; fi
  exit $rc
fi

# --live
log "stopping ${APP_SERVICES[*]}"
compose stop "${APP_SERVICES[@]}"
log "recreating database agentsearch from the dump"
psql_su -d postgres -c "DROP DATABASE agentsearch WITH (FORCE)" -c "CREATE DATABASE agentsearch OWNER as_system"
compose exec -T postgres pg_restore -U postgres -d agentsearch --exit-on-error < "$SRC/agentsearch.dump"
compare agentsearch || log "continuing: investigate the differences above"

ts=$(date +%Y%m%d-%H%M%S)
for d in objects sources; do
  if [ -f "$SRC/$d.tar.gz" ]; then
    [ -d "$DATA/$d" ] && mv "$DATA/$d" "$DATA/$d.pre-restore-$ts"
    tar -C "$DATA" -xzf "$SRC/$d.tar.gz"
    log "restored $d/ (previous copy: $d.pre-restore-$ts)"
  fi
done

# The Postgres chunk index (chunk_index) is part of the dump. Other projections (OpenSearch, when configured) are
# derived data: re-project every live document. Monitors match in Postgres, so there is nothing to re-register.
log "queueing every document for re-projection"
psql_su -d agentsearch -c "DELETE FROM index_state" \
  -c "INSERT INTO outbox (tenant_id, doc_id) SELECT tenant_id, id FROM document WHERE NOT deleted"
log "starting services"
compose up -d --pull never --wait --wait-timeout 300 "${APP_SERVICES[@]}"
log "done. Watch the projector catch up: GET /v1/operator/status (projector_lag_seconds)"
