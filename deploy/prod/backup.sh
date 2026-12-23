#!/bin/bash
# agentsearch nightly backup (run as root by agentsearch-backup.timer, or by hand: sudo backup.sh).
#
# Writes /var/lib/agentsearch/backups/<YYYY-MM-DD>/ (a second run the same day gets -HHMMSS):
#   agentsearch.dump    pg_dump of the agentsearch database, custom format (pg_restore)
#   objects.tar.gz      the object store (/var/lib/agentsearch/objects)
#   sources.tar.gz      the files-connector source folders (/var/lib/agentsearch/sources)
#   secret_key.env      the AS_SECRET_KEY line of the env file (legacy Fernet key; root-only, mode 600)
#   kek.json            the local key-encryption key (/etc/agentsearch/kek.json), without which no stored
#                       connector or SSO secret decrypts (root-only, mode 600)
#   rowcounts.tsv       exact row count per table, taken right after the dump (for restore checks)
#   SHA256SUMS
# Keeps 14 days. Not backed up: OpenSearch (rebuilt from Postgres, restore.sh --reindex), Valkey (caches and run
# streams), and the HF model cache (re-downloaded). Tasks and schedules are Postgres tables and are in the dump. Everything stays on this host: copy it elsewhere yourself.
set -euo pipefail

ENV_FILE=${AS_ENV_FILE:-/etc/agentsearch/agentsearch.env}
# Compose files: AS_COMPOSE_FILE, else COMPOSE_FILE from the env file (e.g. the base plus your own overlay), else the base.
if [ -n "${AS_COMPOSE_FILE:-}" ]; then export COMPOSE_FILE=$AS_COMPOSE_FILE
elif ! grep -q '^COMPOSE_FILE=' "$ENV_FILE" 2>/dev/null; then export COMPOSE_FILE=/opt/agentsearch/deploy/prod/compose.yaml; fi
DATA=${AS_DATA_DIR:-/var/lib/agentsearch}
KEEP_DAYS=${AS_BACKUP_KEEP_DAYS:-14}
ROOT="$DATA/backups"

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
umask 077
compose() { docker compose --env-file "$ENV_FILE" "$@"; }

install -d -m 700 -o root -g root "$ROOT"
DEST="$ROOT/$(date +%F)"
[ -e "$DEST" ] && DEST="$DEST-$(date +%H%M%S)"
TMP="$DEST.partial"
rm -rf "$TMP"
mkdir -m 700 "$TMP"
trap 'rm -rf "$TMP"' EXIT

log() { echo "agentsearch-backup: $*"; }

log "dumping database to $DEST"
compose exec -T postgres pg_dump -U postgres -d agentsearch -Fc > "$TMP/agentsearch.dump"
# Fails loudly if the archive is unreadable.
compose exec -T postgres pg_restore --list < "$TMP/agentsearch.dump" > /dev/null

compose exec -T postgres psql -U postgres -d agentsearch -At -F $'\t' -v ON_ERROR_STOP=1 > "$TMP/rowcounts.tsv" <<'SQL'
SELECT format('SELECT %L, count(*) FROM %I.%I', tablename, schemaname, tablename)
FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename
\gexec
SQL

for d in objects sources; do
  if [ -d "$DATA/$d" ]; then
    tar -C "$DATA" -czf "$TMP/$d.tar.gz" "$d"
  fi
done

# AS_SECRET_KEY is optional once `agentsearch secrets reencrypt` has moved every value to envelope encryption.
grep '^AS_SECRET_KEY=' "$ENV_FILE" > "$TMP/secret_key.env" || : > "$TMP/secret_key.env"
KEK_FILE=${AS_KEK_FILE:-/etc/agentsearch/kek.json}
if [ -f "$KEK_FILE" ]; then cp -- "$KEK_FILE" "$TMP/kek.json"; else log "WARNING: $KEK_FILE missing, not backed up"; fi
chmod 600 "$TMP"/*
(cd "$TMP" && sha256sum -- * > SHA256SUMS)

mv "$TMP" "$DEST"
trap - EXIT
log "done: $(du -sh "$DEST" | cut -f1) in $DEST, $(wc -l < "$DEST/rowcounts.tsv") tables"

# Retention: delete dated backup folders older than KEEP_DAYS (by name, never anything else).
cutoff=$(date -d "-$KEEP_DAYS days" +%F)
for dir in "$ROOT"/20[0-9][0-9]-[01][0-9]-[0-3][0-9]*; do
  [ -d "$dir" ] || continue
  name=$(basename "$dir")
  case "$name" in *.partial) continue ;; esac
  if [[ "${name:0:10}" < "$cutoff" ]]; then
    log "removing expired backup $name"
    rm -rf -- "$dir"
  fi
done
