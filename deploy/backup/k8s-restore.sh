#!/usr/bin/env bash
# agentsearch restore for a Helm install with bundled Postgres (docs/operations.md, "Backup and restore (Kubernetes)").
#
#   k8s-restore.sh -n <ns> [-r <release>] <backup-dir> --scratch [--keep]
#       restore the dump into a scratch database (agentsearch_restore_test) next to the live one, compare every
#       table's row count with rowcounts.tsv, then drop it. Exit 0 = the backup restores and matches. Run monthly.
#   k8s-restore.sh -n <ns> [-r <release>] <backup-dir> --live [--kek-file <kek.json>]
#       replace the live data: stops the worker, puts the data volume's files back, scales api, gateway, projector
#       and web to 0, recreates the database from the dump, checks row counts, queues re-projection into
#       OpenSearch when it is configured, and scales everything back. Writes since the backup are lost.
#
# KEK custody: stored connector and SSO secrets only decrypt with the KEK that was current at backup time. The
# script compares the backup's KEK fingerprint (kek.sha256) or --kek-file with the release's KEK Secret and tells
# you; it never changes the Secret. External Postgres: the provider's PITR, or pg_restore as as_system into a database
# the admin prepared, skipping the EXTENSION entries (docs/security.md §7: pg_restore -l ... | grep -v ' EXTENSION ').

set -euo pipefail

NS=""; REL=agentsearch; MODE=""; KEEP=0; KEK_FILE=""; SRC=""
SCRATCH=agentsearch_restore_test
while [ $# -gt 0 ]; do
  case "$1" in
    -n) NS=$2; shift 2 ;;
    -r) REL=$2; shift 2 ;;
    --scratch) MODE=scratch; shift ;;
    --live) MODE=live; shift ;;
    --keep) KEEP=1; shift ;;
    --kek-file) KEK_FILE=$2; shift 2 ;;
    -*) sed -n '2,20p' "$0"; exit 2 ;;
    *) SRC=$1; shift ;;
  esac
done
[ -n "$NS" ] && [ -n "$MODE" ] && [ -n "$SRC" ] || { sed -n '2,20p' "$0"; exit 2; }
[ -f "$SRC/agentsearch.dump" ] || { echo "$SRC/agentsearch.dump not found" >&2; exit 1; }
k() { kubectl -n "$NS" "$@"; }
log() { echo "agentsearch-restore: $*" >&2; }
sel="app.kubernetes.io/instance=$REL"
pod_of() { k get pod -l "$sel,app.kubernetes.io/component=$1" --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}' 2>/dev/null; }
deploy_of() { k get deploy -l "$sel,app.kubernetes.io/component=$1" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null; }

(cd "$SRC" && shasum -a 256 -c --quiet SHA256SUMS) || { log "checksum mismatch in $SRC"; exit 1; }
PG=$(pod_of postgres || true)
[ -n "$PG" ] || { log "no running bundled postgres pod for release $REL (external Postgres: see the header)"; exit 1; }
psql_su() { k exec -i "$PG" -- psql -U postgres -v ON_ERROR_STOP=1 "$@"; }

# --- KEK check (fingerprints only; key material is never printed)
API_DEPLOY=$(deploy_of api)
KEK_SECRET=$(k get deploy "$API_DEPLOY" -o jsonpath='{.spec.template.spec.volumes[?(@.name=="kek")].secret.secretName}' || true)
want=""
[ -f "$SRC/kek.sha256" ] && want=$(cat "$SRC/kek.sha256")
[ -n "$KEK_FILE" ] && want=$(shasum -a 256 "$KEK_FILE" | cut -d' ' -f1)
if [ -n "$KEK_SECRET" ] && [ -n "$want" ]; then
  have=$(k get secret "$KEK_SECRET" -o jsonpath='{.data.kek\.json}' | base64 -d | shasum -a 256 | cut -d' ' -f1)
  if [ "$have" = "$want" ]; then log "KEK Secret $KEK_SECRET matches the backup's KEK"
  else
    log "WARNING: KEK Secret $KEK_SECRET differs from the backup's KEK. Stored connector and SSO secrets will not"
    log "decrypt until you restore the backed-up kek.json into that Secret (or merge its keys) and restart api and worker."
  fi
elif [ -n "$KEK_SECRET" ]; then
  log "no KEK fingerprint in the backup and no --kek-file: cannot check the KEK (see the header)"
fi

COUNT_SQL="SELECT format('SELECT %L, count(*) FROM %I.%I', tablename, schemaname, tablename) FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename
\\gexec"
compare() {  # database $1 against the backup's rowcounts.tsv
  local got; got=$(mktemp)
  psql_su -d "$1" -At -F $'\t' <<<"$COUNT_SQL" > "$got"
  if diff <(sort "$SRC/rowcounts.tsv") <(sort "$got") > /dev/null; then
    log "row counts match for all $(wc -l < "$got" | tr -d ' ') tables"; rm -f "$got"; return 0
  fi
  log "row counts DIFFER (backup < > restored):"; diff <(sort "$SRC/rowcounts.tsv") <(sort "$got") >&2 || true
  rm -f "$got"; return 1
}

if [ "$MODE" = scratch ]; then
  log "restoring into scratch database $SCRATCH"
  psql_su -d postgres -c "DROP DATABASE IF EXISTS $SCRATCH WITH (FORCE)" -c "CREATE DATABASE $SCRATCH OWNER as_system" > /dev/null
  k exec -i "$PG" -- pg_restore -U postgres -d "$SCRATCH" --exit-on-error < "$SRC/agentsearch.dump"
  rc=0; compare "$SCRATCH" || rc=1
  if [ "$KEEP" = 1 ]; then log "kept $SCRATCH"
  else psql_su -d postgres -c "DROP DATABASE $SCRATCH WITH (FORCE)" > /dev/null; log "dropped $SCRATCH"; fi
  exit $rc
fi

# --- live
SAVED=()   # "deployment=replicas" (bash 3 compatible: no associative arrays)
for c in worker projector gateway api web; do
  d=$(deploy_of "$c"); [ -n "$d" ] || continue
  SAVED+=("$d=$(k get deploy "$d" -o jsonpath='{.spec.replicas}')")
done
WORKER=$(deploy_of worker)
log "stopping the worker ($WORKER)"
k scale deploy "$WORKER" --replicas=0 > /dev/null
k rollout status deploy "$WORKER" --timeout=120s > /dev/null || true
if [ -f "$SRC/files.tar.gz" ]; then
  API=$(pod_of api)
  log "restoring objects/ and sources/ through pod $API (files added after the backup stay)"
  # Python tarfile, not tar: the top-level objects/ and sources/ are volume mount points the app user cannot chmod
  k exec -i "$API" -c api -- python -c 'import sys, tarfile
t = tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz")
for m in t:
    if m.name not in ("objects", "sources"):
        t.extract(m, "/var/lib/agentsearch", filter="data")' < "$SRC/files.tar.gz"
fi
for e in "${SAVED[@]}"; do k scale deploy "${e%%=*}" --replicas=0 > /dev/null; done
k wait --for=delete pod -l "$sel,agentsearch.sn126.com/db-client=true" --timeout=180s > /dev/null 2>&1 || true
log "recreating database agentsearch from the dump"
psql_su -d postgres -c "DROP DATABASE agentsearch WITH (FORCE)" -c "CREATE DATABASE agentsearch OWNER as_system" > /dev/null
k exec -i "$PG" -- pg_restore -U postgres -d agentsearch --exit-on-error < "$SRC/agentsearch.dump"
rc=0; compare agentsearch || { rc=1; log "continuing: investigate the differences above"; }
if k get configmap -l "$sel,app.kubernetes.io/component=config" -o jsonpath='{.items[0].data.AS_INDEX_BACKENDS}' | grep -q opensearch; then
  # The Postgres chunk index is in the dump; OpenSearch is derived data: re-project every live document.
  log "queueing every document for re-projection into OpenSearch"
  psql_su -d agentsearch -c "DELETE FROM index_state" \
    -c "INSERT INTO outbox (tenant_id, doc_id) SELECT tenant_id, id FROM document WHERE NOT deleted" > /dev/null
fi
log "starting the services again"
for e in "${SAVED[@]}"; do k scale deploy "${e%%=*}" --replicas="${e#*=}" > /dev/null; done
for e in "${SAVED[@]}"; do k rollout status deploy "${e%%=*}" --timeout=300s > /dev/null; done
log "done (row counts $( [ $rc = 0 ] && echo match || echo DIFFER ))"
exit $rc
