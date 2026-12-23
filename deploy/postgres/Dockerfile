# Bundled Postgres for the minimal profile: the official postgres:17 image plus
#   - pgvector (PGDG package postgresql-17-pgvector): halfvec HNSW for the dense side of the chunk index;
#   - pg_textsearch (Timescale, release .deb pinned by sha256): BM25 lexical index. It must be preloaded, so the
#     image sets shared_preload_libraries; without it the app falls back to tsvector/GIN (feature-detected).
# Both are PostgreSQL-licensed (scripts/licence/components.json, "extension").
#   docker build -t agentsearch-postgres:17 deploy/postgres
# component: extension pgvector
# component: extension pg_textsearch
FROM postgres:17
ARG TARGETARCH
ARG PG_TEXTSEARCH_VERSION=1.6.1
ARG PG_TEXTSEARCH_SHA256_amd64=d94b3efa913381ef62f6ac49ee7d89d672794275a94e817cf0d1bc8bb30c33e0
ARG PG_TEXTSEARCH_SHA256_arm64=8669cb8ef590664dea17b9628f248fa4115093b3c8b784a0fd2c032c492021df
RUN set -eux; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in amd64) sum="$PG_TEXTSEARCH_SHA256_amd64";; arm64) sum="$PG_TEXTSEARCH_SHA256_arm64";; \
      *) echo "unsupported arch $arch"; exit 1;; esac; \
    apt-get update; \
    apt-get install -y --no-install-recommends postgresql-17-pgvector curl ca-certificates unzip; \
    zip="pg-textsearch-v${PG_TEXTSEARCH_VERSION}-pg17-${arch}.zip"; \
    curl -fsSL -o "/tmp/$zip" \
      "https://github.com/timescale/pg_textsearch/releases/download/v${PG_TEXTSEARCH_VERSION}/$zip"; \
    echo "$sum  /tmp/$zip" | sha256sum -c -; \
    unzip -d /tmp/pgts "/tmp/$zip"; \
    dpkg -i /tmp/pgts/*.deb; \
    rm -rf /tmp/pgts "/tmp/$zip"; \
    apt-get purge -y --auto-remove curl unzip; \
    rm -rf /var/lib/apt/lists/*
# Appended to the sample config that initdb copies, so a fresh data directory preloads pg_textsearch.
# Existing data directories: pass -c shared_preload_libraries=pg_textsearch on the command line (compose does).
RUN echo "shared_preload_libraries = 'pg_textsearch'" >> /usr/share/postgresql/postgresql.conf.sample
