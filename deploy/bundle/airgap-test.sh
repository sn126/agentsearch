#!/usr/bin/env bash
# Air-gapped install test: a one-node k3s (k3d) whose node drops every packet to a public
# address (iptables in the node: pods and image pulls alike), installed only from an offline bundle pushed into a
# registry on the cluster network, then smoke flow, N-1 -> N upgrade with data, and a restore drill.
#
#   deploy/bundle/airgap-test.sh up      <bundle-dir> [<chart.tgz> <image>...]
#                                                       cluster + registry, push the bundle, install. With a chart and
#                                                       local images (an older release: N-1), push those images too and
#                                                       install that chart instead, to test the upgrade to the bundle.
#   deploy/bundle/airgap-test.sh smoke                  bootstrap tenant, files connector sync, search, fast path
#   deploy/bundle/airgap-test.sh upgrade <bundle-dir>   helm upgrade to that bundle's chart+images, check data
#   deploy/bundle/airgap-test.sh drill                  backup, break the data, live restore, check data
#   deploy/bundle/airgap-test.sh down                   delete cluster and registry
#
# Needs: docker, k3d, helm, hauler, kubectl, cosign. The k3s system images (pause, coredns, local-path) come from
# the k3s air-gap images tarball (K3S_AIRGAP_TARBALL), loaded by k3s itself: the node never pulls from the internet.
# Models: the air-gap profile's routing (local vLLM endpoint, local_models_only, validated by the gateway at start)
# with the fake provider answering, so no model server is needed.
set -euo pipefail
cd "$(dirname "$0")/../.."
CLUSTER=as-airgap; REGNAME=as-reg; REGPORT=${AS_TEST_REG_PORT:-5070}
NS=agentsearch; REL=as
K3S_IMAGE=${K3S_IMAGE:-rancher/k3s:v1.36.4-k3s1}
K3S_AIRGAP_TARBALL=${K3S_AIRGAP_TARBALL:-build/k3s-airgap-images.tar.zst}
CTX=k3d-$CLUSTER
k() { kubectl --context "$CTX" -n "$NS" "$@"; }
log() { echo "airgap-test: $*" >&2; }
api_pod() { k get pod -l app.kubernetes.io/component=api -o jsonpath='{.items[0].metadata.name}'; }

push_bundle() {  # $1 bundle dir: verify, load, copy into the in-network registry (once per bundle version)
  local b=$1 a store
  [ -f "build/airgap-pushed-$(cat "$b/version")" ] && return 0
  deploy/bundle/verify.sh "$b"
  a=$(ls "$b"/agentsearch-*.tar.zst)
  store=$(mktemp -d)
  hauler store load --store "$store" --filename "$a"
  hauler store copy --store "$store" --plain-http "registry://localhost:$REGPORT"
  deploy/bundle/verify.sh --registry "localhost:$REGPORT" --insecure "$b"
  hauler store extract --store "$store" -o "$b/extracted" "hauler/agentsearch:$(cat "$b/version")" 2>/dev/null || true
  rm -rf "$store"
  touch "build/airgap-pushed-$(cat "$b/version")"
}

values() {  # test overrides on top of values-airgap.yaml
  cat <<EOF
global: {imageRegistry: "k3d-$REGNAME:5000"}
publicUrl: http://localhost:8180
secrets: {existingSecret: agentsearch}
kek: {existingSecret: agentsearch-kek}
config:
  llmProvider: fake
api: {replicas: 1}
web: {replicas: 1}
database: {bundled: {persistence: {size: 2Gi}}}
persistence: {size: 1Gi}
tei:
  images: {cpu: {tag: "$(cat "$1/tei-tag" 2>/dev/null || echo cpu-1.9)"}}
networkPolicy:
  egress: {modelEndpoints: []}
EOF
}

case "${1:-}" in
  up)
    B=$2; CHART=$(ls "$B"/agentsearch-*.tgz)
    rm -f build/airgap-pushed-*
    k3d registry list | grep -q "$REGNAME" || k3d registry create "$REGNAME" --port "127.0.0.1:$REGPORT"
    push_bundle "$B"
    if [ $# -gt 2 ]; then
      CHART=$3; shift 3
      for img in "$@"; do
        docker tag "$img" "localhost:$REGPORT/$img"; docker push -q "localhost:$REGPORT/$img" > /dev/null
        log "pushed $img (N-1, from the local daemon)"
      done
    fi
    [ -f "$K3S_AIRGAP_TARBALL" ] || { log "need $K3S_AIRGAP_TARBALL (k3s release asset k3s-airgap-images-<arch>.tar.zst)"; exit 1; }
    mkdir -p build/k3s-images && cp "$K3S_AIRGAP_TARBALL" build/k3s-images/
    k3d cluster create "$CLUSTER" --image "$K3S_IMAGE" --servers 1 --agents 0 --no-lb \
      --registry-use "k3d-$REGNAME:5000" -v "$PWD/build/k3s-images:/var/lib/rancher/k3s/agent/images@server:0" \
      --k3s-arg "--disable=traefik@server:0" --k3s-arg "--disable=metrics-server@server:0" --wait
    # Deny egress at the node: drop anything to a non-private address, from the node (image pulls) and from pods.
    N=k3d-$CLUSTER-server-0
    for chain in OUTPUT FORWARD; do
      docker exec "$N" iptables -I "$chain" 1 -d 0.0.0.0/0 -j DROP
      for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 127.0.0.0/8; do
        docker exec "$N" iptables -I "$chain" 1 -d "$net" -j ACCEPT
      done
    done
    if docker exec "$N" wget -q -T 5 -O /dev/null https://ghcr.io 2>/dev/null; then
      log "FAIL: the node reached the internet"; exit 1; fi
    log "node has no route to the internet (ghcr.io unreachable)"
    kubectl --context "$CTX" create namespace "$NS"
    kubectl --context "$CTX" label namespace "$NS" pod-security.kubernetes.io/enforce=restricted
    k create secret generic agentsearch \
      --from-literal=AS_GATEWAY_INTERNAL_TOKEN="$(openssl rand -hex 32)" --from-literal=AS_ADMIN_TOKEN="$(openssl rand -hex 32)" \
      --from-literal=AS_PG_APP_PASSWORD="$(openssl rand -hex 24)" --from-literal=AS_PG_SYSTEM_PASSWORD="$(openssl rand -hex 24)" \
      --from-literal=AS_PG_SUPERUSER_PASSWORD="$(openssl rand -hex 24)" > /dev/null
    kek=$(mktemp -d)
    (cd backend && uv run python -m agentsearch.cli keys kek-generate --out "$kek/kek.json" > /dev/null)
    k create secret generic agentsearch-kek --from-file=kek.json="$kek/kek.json" > /dev/null; rm -rf "$kek"
    values "$B" > build/airgap-values.yaml
    tar -xzOf "$CHART" agentsearch/values-airgap.yaml > build/airgap-profile.yaml
    helm --kube-context "$CTX" install "$REL" "$CHART" -n "$NS" \
      -f build/airgap-profile.yaml -f build/airgap-values.yaml --wait --timeout 15m
    k get pods
    ;;
  smoke)
    P=$(api_pod)
    KEY=$(k exec "$P" -c api -- python -m agentsearch.cli bootstrap --tenant acme --user admin@acme.test \
      | python3 -c 'import ast,sys; print(ast.literal_eval(sys.stdin.read())["api_key"])')
    k exec "$P" -c api -- sh -c 'mkdir -p /var/lib/agentsearch/sources/acme/docs && printf "Travel policy: economy class for flights under six hours. Approval by the cost-centre owner.\n" > /var/lib/agentsearch/sources/acme/docs/travel-policy.txt'
    k port-forward "svc/$REL-agentsearch-api" 18180:8180 > /dev/null 2>&1 & PF=$!
    for _ in $(seq 1 30); do curl -sf localhost:18180/healthz > /dev/null && break; sleep 1; done
    trap 'kill $PF 2>/dev/null || true' EXIT
    H=(-H "Authorization: Bearer $KEY" -H 'content-type: application/json')
    curl -sf "${H[@]}" localhost:18180/v1/me > /dev/null || { log "FAIL: /v1/me"; exit 1; }; log "auth ok"
    C=$(curl -sf "${H[@]}" -X POST localhost:18180/v1/connectors \
      -d '{"kind":"files","name":"docs","config":{"root":"/var/lib/agentsearch/sources/acme/docs"}}')
    CID=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["id"])' "$C")
    curl -sf "${H[@]}" -X POST "localhost:18180/v1/connectors/$CID/sync" > /dev/null
    for _ in $(seq 1 60); do
      n=$(curl -sf "${H[@]}" -X POST localhost:18180/v1/search -d '{"objective":"travel policy economy flights"}' | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("results", [])))' || echo 0)
      [ "$n" -gt 0 ] && break; sleep 5
    done
    [ "$n" -gt 0 ] || { log "FAIL: search found nothing"; exit 1; }
    log "search ok ($n results)"
    R=$(curl -sf "${H[@]}" -X POST localhost:18180/v1/chat/messages -d '{"message":"What is the travel policy for flights?","mode":"quick"}')
    log "fast path: $(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print("run", d["run_id"], "path", d.get("path"), len(d.get("sources", [])), "instant sources")' "$R")"
    ;;
  upgrade)
    B=$2
    push_bundle "$B"
    values "$B" > build/airgap-values.yaml
    before=$(k exec "$(k get pod -l app.kubernetes.io/component=postgres -o name)" -- psql -U postgres -d agentsearch -At -c "SELECT count(*) FROM document")
    tar -xzOf "$B"/agentsearch-*.tgz agentsearch/values-airgap.yaml > build/airgap-profile.yaml
    helm --kube-context "$CTX" upgrade "$REL" "$B"/agentsearch-*.tgz -n "$NS" \
      -f build/airgap-profile.yaml -f build/airgap-values.yaml --wait --timeout 15m
    after=$(k exec "$(k get pod -l app.kubernetes.io/component=postgres -o name)" -- psql -U postgres -d agentsearch -At -c "SELECT count(*) FROM document")
    log "documents before $before, after $after"; [ "$before" = "$after" ]
    ;;
  drill)
    D=$(deploy/backup/k8s-backup.sh -n "$NS" -r "$REL" -o build/drill --kek-out build/drill-kek)
    PG=$(k get pod -l app.kubernetes.io/component=postgres -o name)
    k exec "$PG" -- psql -U postgres -d agentsearch -c "DELETE FROM chunk_index; UPDATE document SET title = 'CORRUPTED'" > /dev/null
    deploy/backup/k8s-restore.sh -n "$NS" -r "$REL" "$D" --scratch
    deploy/backup/k8s-restore.sh -n "$NS" -r "$REL" "$D" --live
    k exec "$PG" -- psql -U postgres -d agentsearch -At -c "SELECT count(*) FROM document WHERE title = 'CORRUPTED'" | grep -qx 0
    log "restore drill ok"
    ;;
  down)
    k3d cluster delete "$CLUSTER" || true
    k3d registry delete "$REGNAME" || true
    ;;
  *) sed -n '2,14p' "$0"; exit 2 ;;
esac
