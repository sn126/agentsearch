#!/usr/bin/env bash
# agentsearch backup for a Helm install (docs/operations.md, "Backup and restore (Kubernetes)").
#
#   k8s-backup.sh -n <namespace> [-r <release>] [-o <dir>] [--kek-out <dir>] [--no-files]
#
# Writes <dir>/<release>-<UTC time>/:
#   agentsearch.dump   pg_dump of the database, custom format (pg_restore). Bundled Postgres: taken inside the
#                      postgres pod. External Postgres: set AS_BACKUP_DB_URL to a URL of the schema owner (as_system)
#                      reachable from here and have pg_dump >= 17 on PATH; it dumps with --enable-row-security, which
#                      works without BYPASSRLS (docs/security.md §7). Or use your provider's backups/PITR.
#   rowcounts.tsv      exact row count per table, taken right after the dump (restore checks)
#   files.tar.gz       the shared data volume (objects/: staged sync batches; sources/: files-connector folders)
#   manifest.txt       release, chart and image versions, migrations applied, time
#   SHA256SUMS
# The KEK is NOT written next to the dump. With --kek-out <dir> its Secret's kek.json is copied to
# <dir>/<release>-<time>-kek.json (mode 600) for separate custody: a dump is useless for connector and SSO secrets
# without the matching KEK, and the two together are everything an attacker needs. With a KMS KEK (azure-kv://,
# aws-kms://, ...) there is nothing to copy: keep the KMS key's deletion protection on.
# Not backed up: OpenSearch (rebuilt from Postgres on restore), Valkey (caches and run streams), model weights (in
# the bundle's models image).
set -euo pipefail

NS=""; REL=agentsearch; OUT=./backups; KEK_OUT=""; FILES=1
while [ $# -gt 0 ]; do
  case "$1" in
    -n) NS=$2; shift 2 ;;
    -r) REL=$2; shift 2 ;;
    -o) OUT=$2; shift 2 ;;
    --kek-out) KEK_OUT=$2; shift 2 ;;
    --no-files) FILES=0; shift ;;
    *) sed -n '2,20p' "$0"; exit 2 ;;
  esac
done
[ -n "$NS" ] || { echo "-n <namespace> is required" >&2; exit 2; }
umask 077
k() { kubectl -n "$NS" "$@"; }
log() { echo "agentsearch-backup: $*" >&2; }
sel="app.kubernetes.io/instance=$REL"
pod_of() { k get pod -l "$sel,app.kubernetes.io/component=$1" --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}' 2>/dev/null; }

PG=$(pod_of postgres || true)
API=$(pod_of api || true)
[ -n "$API" ] || { log "no running api pod for release $REL in $NS"; exit 1; }
DEST="$OUT/$REL-$(date -u +%Y%m%dT%H%M%SZ)"
TMP="$DEST.partial"
mkdir -p "$TMP"
trap 'rm -rf "$TMP"' EXIT

COUNT_SQL="SELECT format('SELECT %L, count(*) FROM %I.%I', tablename, schemaname, tablename) FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
if [ -n "${AS_BACKUP_DB_URL:-}" ]; then
  log "dumping the external database with local pg_dump"
  # as_system without BYPASSRLS (managed Postgres): row security on, the system_all policies show every row
  pg_dump -Fc --enable-row-security -d "$AS_BACKUP_DB_URL" > "$TMP/agentsearch.dump"
  psql -d "$AS_BACKUP_DB_URL" -At -F $'\t' -v ON_ERROR_STOP=1 <<<"$COUNT_SQL
\gexec" > "$TMP/rowcounts.tsv"
elif [ -n "$PG" ]; then
  log "dumping database agentsearch in pod $PG"
  k exec "$PG" -- pg_dump -U postgres -d agentsearch -Fc > "$TMP/agentsearch.dump"
  k exec -i "$PG" -- psql -U postgres -d agentsearch -At -F $'\t' -v ON_ERROR_STOP=1 <<<"$COUNT_SQL
\gexec" > "$TMP/rowcounts.tsv"
  # fails loudly if the archive is unreadable
  k exec -i "$PG" -- pg_restore --list < "$TMP/agentsearch.dump" > /dev/null
else
  log "no bundled postgres pod: set AS_BACKUP_DB_URL for an external database"; exit 1
fi

if [ "$FILES" = 1 ]; then
  log "archiving the data volume from pod $API"
  k exec "$API" -c api -- tar -C /var/lib/agentsearch -czf - objects sources > "$TMP/files.tar.gz"
fi

{
  echo "release=$REL namespace=$NS time=$(date -u +%FT%TZ)"
  helm -n "$NS" list -f "^$REL\$" -o json 2>/dev/null | tr -d '\n' | sed 's/^/helm=/' || true; echo
  echo "images=$(k get pod "$API" -o jsonpath='{.spec.containers[*].image}')"
  echo "migrations=$(k exec "$API" -c api -- python -c 'from agentsearch.db.migrate import MIGRATIONS; print(max(f.name for f in MIGRATIONS.glob("*.sql")))')"
  echo "tables=$(wc -l < "$TMP/rowcounts.tsv" | tr -d ' ')"
} > "$TMP/manifest.txt"

API_DEPLOY=$(k get deploy -l "$sel,app.kubernetes.io/component=api" -o jsonpath='{.items[0].metadata.name}')
KEK_SECRET=$(k get deploy "$API_DEPLOY" -o jsonpath='{.spec.template.spec.volumes[?(@.name=="kek")].secret.secretName}')
if [ -n "$KEK_SECRET" ]; then
  # fingerprint only (restore checks that the live KEK still matches); never the key itself
  k get secret "$KEK_SECRET" -o jsonpath='{.data.kek\.json}' | base64 -d | shasum -a 256 | cut -d' ' -f1 > "$TMP/kek.sha256"
  if [ -n "$KEK_OUT" ]; then
    mkdir -p "$KEK_OUT"
    KF="$KEK_OUT/$(basename "$DEST")-kek.json"
    k get secret "$KEK_SECRET" -o jsonpath='{.data.kek\.json}' | base64 -d > "$KF"
    chmod 600 "$KF"
    log "KEK copied to $KF: store it apart from the dump (separate custody)"
  else
    log "KEK not copied (no --kek-out): make sure Secret $KEK_SECRET is in your secret store's backups"
  fi
else
  log "the release uses a KMS KEK (no kek Secret mounted): keep the KMS key's deletion protection on"
fi

(cd "$TMP" && shasum -a 256 -- * > SHA256SUMS)
mv "$TMP" "$DEST"
trap - EXIT
log "done: $(du -sh "$DEST" | cut -f1) in $DEST, $(wc -l < "$DEST/rowcounts.tsv" | tr -d ' ') tables"
echo "$DEST"
