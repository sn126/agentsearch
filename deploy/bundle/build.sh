#!/usr/bin/env bash
# Build the signed offline bundle (docs/install.md §1): images + model weights + Helm chart + CycloneDX SBOM in one
# Hauler archive, signed with cosign. Runs on a build machine with network access; the result installs with none.
#
#   deploy/bundle/build.sh [--version V] [--platform linux/amd64|linux/arm64] [--with-rerank-base] [--out DIR]
#                          [--key cosign.key] [--skip-build] [--skip-sbom]
#
#   --version         bundle/app version (default: git describe, or the short commit)
#   --platform        one architecture per bundle (default linux/amd64, the usual cluster)
#   --with-rerank-base  also ship bge-reranker-base (+1.1 GB)
#   --key             cosign private key file (default deploy/bundle/keys/cosign.key, gitignored;
#                     COSIGN_PASSWORD from the environment). Created with `cosign generate-key-pair` if missing
#                     only when --new-key is given.
#   --hf-cache        Hugging Face cache to take weights from: a directory, or docker-volume:<name> (default
#                     docker-volume:agentsearch_hf, the dev stack's cache). Missing models are downloaded into it.
#
# Output in --out (default build/bundle/<version>-<arch>/):
#   agentsearch-<version>-<arch>.tar.zst              the Hauler store (hauler store load)
#   agentsearch-<version>-<arch>.tar.zst.sigstore.json  cosign signature of the archive
#   images.txt  sbom.cdx.json  agentsearch-<version>.tgz  cosign.pub  SHA256SUMS
#
# Trust chain: the archive signature covers everything inside (third-party images included, by digest, see
# images.txt). Our own images (backend, web, postgres, models) also carry their own cosign signatures, and the
# backend image an SBOM attestation, so admission control in the customer's cluster can check them by key.
# Signatures use a key file and no transparency log (air-gapped verification); keyless signing is later.
set -euo pipefail
cd "$(dirname "$0")/../.."
ROOT=$PWD

VERSION=""; PLATFORM=linux/amd64; RERANK_BASE=0; OUT=""; KEY=deploy/bundle/keys/cosign.key; NEW_KEY=0
SKIP_BUILD=0; SKIP_SBOM=0; HF_CACHE=docker-volume:agentsearch_hf
while [ $# -gt 0 ]; do
  case "$1" in
    --version) VERSION=$2; shift 2 ;;
    --platform) PLATFORM=$2; shift 2 ;;
    --with-rerank-base) RERANK_BASE=1; shift ;;
    --out) OUT=$2; shift 2 ;;
    --key) KEY=$2; shift 2 ;;
    --new-key) NEW_KEY=1; shift ;;
    --hf-cache) HF_CACHE=$2; shift 2 ;;
    --skip-build) SKIP_BUILD=1; shift ;;
    --skip-sbom) SKIP_SBOM=1; shift ;;
    *) sed -n '2,30p' "$0"; exit 2 ;;
  esac
done
for t in docker hauler cosign helm; do command -v $t > /dev/null || { echo "$t is required" >&2; exit 2; }; done
[ -n "$VERSION" ] || VERSION=$(git describe --tags --always --dirty 2>/dev/null || git rev-parse --short HEAD)
VERSION=${VERSION#v}
ARCH=${PLATFORM#linux/}
case "$ARCH" in amd64) TEI_TAG=cpu-1.9 ;; arm64) TEI_TAG=cpu-arm64-latest ;; *) echo "unsupported $PLATFORM" >&2; exit 2 ;; esac
TEI_TAG=${AS_BUNDLE_TEI_TAG:-$TEI_TAG}
OUT=${OUT:-build/bundle/$VERSION-$ARCH}
NAME=agentsearch-$VERSION-$ARCH
WORK=$(mktemp -d "${TMPDIR:-/tmp}/as-bundle.XXXXXX")
REG_PORT=${AS_BUNDLE_REG_PORT:-5055}
REG=localhost:$REG_PORT
step() { echo; echo "=== $*"; }
cleanup() { [ -n "${REG_PID:-}" ] && kill "$REG_PID" 2>/dev/null; rm -rf "$WORK"; }
trap cleanup EXIT
mkdir -p "$OUT"

# Model weights: hub id -> directory name in the models image (= tei.*.dir in the Helm values)
MODELS=("BAAI/bge-small-en-v1.5=bge-small-en-v1.5" "cross-encoder/ms-marco-MiniLM-L-6-v2=ms-marco-MiniLM-L-6-v2")
[ "$RERANK_BASE" = 1 ] && MODELS+=("BAAI/bge-reranker-base=bge-reranker-base")
THIRD_PARTY=(
  "ghcr.io/huggingface/text-embeddings-inference:$TEI_TAG"
  "valkey/valkey:8.1"
  "opensearchproject/opensearch:3.3.0"
  "caddy:2.10"
)

if [ ! -f "$KEY" ]; then
  [ "$NEW_KEY" = 1 ] || { echo "no signing key at $KEY (pass --new-key to create one)" >&2; exit 2; }
  step "creating a cosign key pair in $(dirname "$KEY") (COSIGN_PASSWORD protects the private key)"
  mkdir -p "$(dirname "$KEY")"; chmod 700 "$(dirname "$KEY")"
  if [ -z "${COSIGN_PASSWORD:-}" ]; then
    (umask 077; openssl rand -hex 24 > "$(dirname "$KEY")/cosign.password")
    COSIGN_PASSWORD=$(cat "$(dirname "$KEY")/cosign.password"); export COSIGN_PASSWORD
  fi
  (cd "$(dirname "$KEY")" && cosign generate-key-pair > /dev/null 2>&1)
  [ "$(dirname "$KEY")/cosign.key" = "$KEY" ] || mv "$(dirname "$KEY")/cosign.key" "$KEY"
fi
PUB=${KEY%.key}.pub
# key password: COSIGN_PASSWORD, else <key dir>/cosign.password (gitignored, mode 600); never printed
if [ -z "${COSIGN_PASSWORD:-}" ] && [ -f "$(dirname "$KEY")/cosign.password" ]; then
  COSIGN_PASSWORD=$(cat "$(dirname "$KEY")/cosign.password"); export COSIGN_PASSWORD
fi
# a signing config with no transparency log and no timestamp authority: key-file signatures that verify offline
cosign signing-config create --out "$WORK/signing-config.json" > /dev/null

if [ "$SKIP_BUILD" = 0 ]; then
  step "building images for $PLATFORM, tag $VERSION"
  docker build --platform "$PLATFORM" -f deploy/prod/backend.Dockerfile -t "agentsearch-backend:$VERSION" .
  docker build --platform "$PLATFORM" -f deploy/prod/web.Dockerfile --build-arg "AS_WEB_BASE_PATH=${AS_WEB_BASE_PATH:-}" -t "agentsearch-web:$VERSION" .
  docker build --platform "$PLATFORM" -t "agentsearch-postgres:17" -t "agentsearch-postgres:17-$VERSION" deploy/postgres
fi

step "staging model weights"
STAGE=$WORK/models; mkdir -p "$STAGE"
for m in "${MODELS[@]}"; do
  id=${m%%=*}; dir=${m#*=}; cache="models--${id//\//--}"
  if [[ $HF_CACHE == docker-volume:* ]]; then
    vol=${HF_CACHE#docker-volume:}
    # copy the current snapshot (symlinks resolved) out of the volume; download it first if it is missing
    docker run --rm -v "$vol:/data" -v "$STAGE:/out" -e ID="$id" -e C="$cache" -e D="$dir" \
      python:3.12-slim-bookworm sh -c '
        set -e
        if [ ! -f "/data/$C/refs/main" ]; then
          pip -q install "huggingface_hub==0.36.*" >/dev/null && HF_HOME=/tmp/hf python -c "import os; from huggingface_hub import snapshot_download as s; s(os.environ[\"ID\"], cache_dir=\"/data\")"
        fi
        rev=$(cat "/data/$C/refs/main"); cp -RL "/data/$C/snapshots/$rev" "/out/$D"'
  else
    rev=$(cat "$HF_CACHE/$cache/refs/main"); cp -RL "$HF_CACHE/$cache/snapshots/$rev" "$STAGE/$dir"
  fi
  # TEI needs the model, its config and tokenizer. TEI's CPU images run ONNX (onnx/model.onnx), its GPU images
  # safetensors: keep those two, drop the quantised ONNX variants, OpenVINO and other-framework duplicates.
  rm -rf "$STAGE/$dir/openvino"
  if [ -d "$STAGE/$dir/onnx" ]; then
    find "$STAGE/$dir/onnx" -type f ! -name model.onnx ! -name model.onnx_data -delete
  fi
  if [ -f "$STAGE/$dir/model.safetensors" ]; then rm -f "$STAGE/$dir/pytorch_model.bin"; fi
  rm -f "$STAGE/$dir"/{tf_model.h5,flax_model.msgpack,rust_model.ot}
  if [ ! -f "$STAGE/$dir/onnx/model.onnx" ] && [ ! -f "$STAGE/$dir/model.safetensors" ]; then
    echo "no weights staged for $id" >&2; exit 1
  fi
  echo "$id -> $dir ($(du -sh "$STAGE/$dir" | cut -f1))"
done
docker build --platform "$PLATFORM" -f deploy/bundle/models.Dockerfile -t "agentsearch-models:$VERSION" "$STAGE"

if [ "$SKIP_SBOM" = 0 ]; then
  step "licence gate + CycloneDX SBOM"
  scripts/licence-gate > "$WORK/licence-gate.log" || { tail -30 "$WORK/licence-gate.log"; exit 1; }
fi
cp build/licences/sbom.cdx.json "$OUT/sbom.cdx.json"

step "packaging the Helm chart $VERSION"
helm lint deploy/helm/agentsearch > /dev/null
helm package deploy/helm/agentsearch --version "$VERSION" --app-version "$VERSION" -d "$WORK" > /dev/null
cp "$WORK/agentsearch-$VERSION.tgz" "$OUT/"

step "pushing our images to a scratch registry ($REG) and signing them"
mkdir -p "$WORK/reg-store"
# hauler serves only an existing store: seed it with one small file
echo "$VERSION" > "$WORK/seed.txt"; hauler store add file "$WORK/seed.txt" --store "$WORK/reg-store" > /dev/null
hauler store serve registry --store "$WORK/reg-store" --directory "$WORK/registry" --port "$REG_PORT" --readonly=false \
  > "$WORK/registry.log" 2>&1 &
REG_PID=$!
for _ in $(seq 1 30); do curl -sf "http://$REG/v2/" > /dev/null && break; sleep 1; done
curl -sf "http://$REG/v2/" > /dev/null || { tail -5 "$WORK/registry.log" >&2; echo "scratch registry did not start" >&2; exit 1; }
OURS=("agentsearch-backend:$VERSION" "agentsearch-web:$VERSION" "agentsearch-postgres:17" "agentsearch-models:$VERSION")
for img in "${OURS[@]}"; do
  docker tag "$img" "$REG/$img"
  docker push -q "$REG/$img" > /dev/null
  digest=$(docker buildx imagetools inspect "$REG/$img" --format '{{json .Manifest.Digest}}' | tr -d '"')
  ref="$REG/${img%%:*}@$digest"
  cosign sign --yes --key "$KEY" --signing-config "$WORK/signing-config.json" --allow-insecure-registry "$ref" > /dev/null 2>&1 \
    || cosign sign --yes --key "$KEY" --signing-config "$WORK/signing-config.json" --allow-insecure-registry "$ref"
  if [[ $img == agentsearch-backend:* ]]; then
    cosign attest --yes --key "$KEY" --signing-config "$WORK/signing-config.json" --allow-insecure-registry --type cyclonedx \
      --predicate "$OUT/sbom.cdx.json" "$ref" > /dev/null 2>&1
  fi
  echo "$img@$digest signed"
done

step "assembling the Hauler store"
STORE=$WORK/store
for img in "${OURS[@]}"; do
  # pulls the signature (and the SBOM attestation) along, and checks the signature on the way in
  hauler store add image "$REG/$img" --store "$STORE" --key "$PUB" > /dev/null
done
for img in "${THIRD_PARTY[@]}"; do
  hauler store add image "$img" --store "$STORE" --platform "$PLATFORM" > /dev/null
done
(cd "$OUT" && hauler store add chart "agentsearch-$VERSION.tgz" --repo . --store "$STORE" > /dev/null)
hauler store add file "$OUT/sbom.cdx.json" --store "$STORE" --name sbom.cdx.json > /dev/null
hauler store info --store "$STORE" -o json > "$WORK/info.json" 2>/dev/null || hauler store info --store "$STORE" > "$WORK/info.txt"
# images.txt: every image the bundle holds, with its digest (what the archive signature vouches for)
{ for img in "${OURS[@]}"; do echo "$img $(docker buildx imagetools inspect "$REG/$img" --format '{{json .Manifest.Digest}}' | tr -d '"')"; done
  for img in "${THIRD_PARTY[@]}"; do echo "$img $(docker buildx imagetools inspect "$img" --format '{{json .Manifest.Digest}}' | tr -d '"')"; done
} > "$OUT/images.txt"
hauler store add file "$OUT/images.txt" --store "$STORE" --name images.txt > /dev/null

step "saving and signing $NAME.tar.zst"
(cd "$WORK" && hauler store save --store "$STORE" --filename "$NAME.tar.zst" > /dev/null)
mv "$WORK/$NAME.tar.zst" "$OUT/"
cosign sign-blob --yes --key "$KEY" --signing-config "$WORK/signing-config.json" --bundle "$OUT/$NAME.tar.zst.sigstore.json" \
  "$OUT/$NAME.tar.zst" > /dev/null
cp "$PUB" "$OUT/cosign.pub"
echo "$VERSION" > "$OUT/version"; echo "$TEI_TAG" > "$OUT/tei-tag"
(cd "$OUT" && shasum -a 256 "$NAME.tar.zst" "$NAME.tar.zst.sigstore.json" "agentsearch-$VERSION.tgz" sbom.cdx.json images.txt cosign.pub > SHA256SUMS)
step "done: $OUT"
ls -l "$OUT"
du -sh "$OUT/$NAME.tar.zst"
