#!/usr/bin/env bash
# Verify an agentsearch offline bundle (docs/install.md §1.1). Needs cosign; with --registry also the images.
#
#   deploy/bundle/verify.sh [--key cosign.pub] [--registry registry.corp.example/agentsearch [--insecure]] <bundle-dir>
#
#   1. SHA256SUMS of every file in the bundle directory
#   2. the cosign signature of the archive (key file; no transparency log, so it works offline)
#   3. with --registry, after `hauler store copy`: the cosign signature of each of our images in the registry, by
#      the digest recorded in images.txt, and the SBOM attestation of the backend image
# Use the public key you received out of band (--key), not only the cosign.pub shipped next to the archive.
set -euo pipefail
KEY=""; REGISTRY=""; INSECURE=()
while [ $# -gt 0 ]; do
  case "$1" in
    --key) KEY=$2; shift 2 ;;
    --registry) REGISTRY=${2%/}; shift 2 ;;
    --insecure) INSECURE=(--allow-insecure-registry --allow-http-registry); shift ;;
    -*) sed -n '2,12p' "$0"; exit 2 ;;
    *) DIR=$1; shift ;;
  esac
done
[ -n "${DIR:-}" ] || { sed -n '2,12p' "$0"; exit 2; }
KEY=${KEY:-$DIR/cosign.pub}; KEY=$(cd "$(dirname "$KEY")" && pwd)/$(basename "$KEY")
cd "$DIR"
ok() { echo "OK   $*"; }

shasum -a 256 -c --quiet SHA256SUMS && ok "checksums ($(wc -l < SHA256SUMS | tr -d ' ') files)"
for a in agentsearch-*.tar.zst; do
  cosign verify-blob --key "$KEY" --bundle "$a.sigstore.json" --insecure-ignore-tlog=true "$a" > /dev/null 2>&1 \
    || { echo "FAIL signature of $a" >&2; exit 1; }
  ok "signature of $a"
done
if [ -n "$REGISTRY" ]; then
  while read -r img digest; do
    case "$img" in agentsearch-*) ;; *) continue ;; esac
    ref="$REGISTRY/${img%%:*}@$digest"
    cosign verify --key "$KEY" --insecure-ignore-tlog=true "${INSECURE[@]}" "$ref" > /dev/null 2>&1 \
      || { echo "FAIL image signature $ref" >&2; exit 1; }
    ok "image signature $img"
    if [[ $img == agentsearch-backend:* ]]; then
      cosign verify-attestation --key "$KEY" --insecure-ignore-tlog=true --type cyclonedx "${INSECURE[@]}" "$ref" \
        > /dev/null 2>&1 || { echo "FAIL SBOM attestation $ref" >&2; exit 1; }
      ok "SBOM attestation $img"
    fi
  done < images.txt
fi
echo "bundle verified"
