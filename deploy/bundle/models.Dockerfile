# agentsearch model weights as an OCI image (offline bundle, deploy/bundle/build.sh). TEI pods copy one directory
# from it at start (Helm: tei.modelSource=image; compose: the `models` setup service), so weights travel, are signed
# and are scanned like every other image, and nothing is downloaded at run time.
# Base: the backend image's base, so the registry and the bundle store its layers once; it supplies `cp` and `sh`.
# Build context: a staging directory with one folder per model (config.json, tokenizer, safetensors ...).
# component: model BAAI/bge-small-en-v1.5
# component: model cross-encoder/ms-marco-MiniLM-L-6-v2
# component: model BAAI/bge-reranker-base
FROM python:3.12-slim-bookworm
COPY --chmod=0444 . /models/
RUN find /models -type d -exec chmod 0555 {} + && useradd --system --uid 10001 --no-create-home agentsearch
USER 10001
CMD ["ls", "-l", "/models"]
