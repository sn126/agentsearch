# Chunk index: Postgres (default) and OpenSearch

Search runs in Postgres in the minimal profile; OpenSearch is there for the scale profile. Both sit
behind one interface, `ChunkIndex` (`backend/src/agentsearch/index/base.py`), fed by the same outbox projector.
Facts, ACLs and identity stay in Postgres in every profile, and search re-checks every hit against Postgres
(`acl.readable_docs`), so a stale projection can only narrow results.

## Design

| Part | Postgres backend (`index/pg.py`) | OpenSearch backend (`index/opensearch.py`) |
|---|---|---|
| Projection | table `chunk_index` (migration 0036), written by the projector inside its outbox transaction | index `as_chunks_v1`, written before the projector commits (idempotent) |
| Dense | `halfvec(384)` HNSW (m 16, ef_construction 64), cosine, `hnsw.ef_search` 100, iterative scan (relaxed order, re-sorted) under the filter | Lucene HNSW kNN with filter |
| Lexical | **pg_textsearch BM25** (`<@>`, index `chunk_index_bm25` over `title ' ' text`, migration 0037) when the extension and index exist; else **tsvector/GIN** (`title` A, `text` B, equal weights) ranked with `ts_rank_cd` over all query terms; candidates are chunks with any query term found in at most 2000 chunks (pg_stats element frequencies; a stand-in for IDF that bounds latency) | BM25 `multi_match` over `title^2`, `text` |
| Title list | `title_tsv` GIN, titles covering "2<75%" of the stemmed query terms, as one tsquery (OR of ANDs) | `match` on `title`, `minimum_should_match` "2<75%" |
| Visibility | `tenant_id = t AND acl_set_id = ANY(R(u))`, R(u) = `acl.visible_set_ids` (deny wins) computed under RLS; the recall statements run on the system connection because RLS blocks GIN use for `@@` (not leakproof) | terms filter on the acl_set ids R(u) |
| Fusion, ACL re-check, rerank, excerpts | unchanged in `retrieval/search.py` (RRF, `readable_docs`, MiniLM, sentence excerpts) | same |

The lexical mode is probed once per process (`pg.probe`) and logged at API and projector start; `agentsearch index
status` and `GET /v1/admin/health` (`chunk_index`) report it. `AS_PG_LEXICAL=bm25|tsvector` forces a mode.

Monitors now match in Postgres for both backends (`index/monitors.py`: every stemmed query term in the title or text,
as the percolator's `cross_fields` AND did). The OpenSearch percolator index is no longer written or read.

Document text: each version's text is in `document_version.text` (migration 0038). `/v1/documents` and `extract` read
it, falling back to the object-store blob for versions written before the migration until the backfill copies them.
The writer writes no blob by default (`AS_DOC_TEXT_BLOBS=false`), and the connector sync deletes each
staged NDJSON batch once it is processed (`AS_KEEP_SYNC_BATCHES=false`); see docs/data-lifecycle.md.

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `AS_SEARCH_BACKEND` | `postgres` | the backend `search()` reads |
| `AS_INDEX_BACKENDS` | (= search backend) | comma-separated backends the projector writes, e.g. `postgres,opensearch` |
| `AS_PG_LEXICAL` | `auto` | `auto` = BM25 when pg_textsearch and its index exist, else tsvector |
| `AS_PG_EF_SEARCH` | `100` | `hnsw.ef_search` for the kNN list |
| `AS_DOC_TEXT_BLOBS` | `false` | also write each version's text to the object store (raw copy) |

Commands: `agentsearch index status`; `agentsearch index backfill [--tenant NAME] [--batch N] [--no-text]` (builds
`chunk_index` from `chunk` + `document` with the stored embeddings, no re-embedding; copies blob text into
`document_version.text`; prunes stale rows; creates the BM25 index if possible; idempotent, safe next to a running
projector); `agentsearch index lexical` (create the BM25 index after installing pg_textsearch).

## Extension sets on managed Postgres

pgvector is required (migration 0036 runs `CREATE EXTENSION IF NOT EXISTS vector`; on managed services an admin
creates it first). The queries use `halfvec` (pgvector ≥ 0.7) and iterative index scans (≥ 0.8; on older versions the
setting is ignored and filtered kNN can return fewer than k rows). pg_textsearch is optional; without it the
`tsvector` fallback is used automatically and is the guaranteed path.

| Provider | pgvector | pg_textsearch | Lexical mode | Notes |
|---|---|---|---|---|
| Bundled (`deploy/postgres`, also CloudNativePG + same extensions) | PGDG package (1.0.0 at build time) | 1.6.1 release .deb, preloaded | BM25 | image sets `shared_preload_libraries=pg_textsearch` |
| Amazon RDS for PostgreSQL 17/18 | 0.8.6 | not offered | tsvector | `CREATE EXTENSION vector` as `rds_superuser` |
| Amazon Aurora PostgreSQL | 0.8.2 | not offered | tsvector | as RDS |
| Google Cloud SQL for PostgreSQL ≥ 17 | 0.8.5 | offered (PG 17+) | BM25 | `CREATE EXTENSION` as a `cloudsqlsuperuser` member; then `agentsearch index lexical` if the extension came after migration 0037 |
| Google AlloyDB | 0.8.5 | offered (1.3) | BM25 | as Cloud SQL |
| Azure Database for PostgreSQL Flexible Server | 0.8.7 | not offered | tsvector | allow-list `VECTOR` in the `azure.extensions` server parameter, then `CREATE EXTENSION vector` |

Roles on these providers: the admin cannot grant BYPASSRLS (Azure only from PG16); agentsearch does not need it.
The setup SQL an admin runs, including `GRANT as_system TO CURRENT_USER` for ownership, is in
[security.md section 7](security.md#7-database-roles-and-row-level-security).

Sources: the providers' extension pages (accessed 2026-12-15); Cloud SQL extensions page re-checked
2026-12-16 (pg_textsearch "requires PostgreSQL 17 or later", pgvector 0.8.5 on PG 13+). Re-check before each release.

## Measurements

See "Results" below; regenerate with

```
cd backend
uv run python -m agentsearch.evals.retrieval --gate          # nDCG@10 / recall per backend and lexical mode, $0
uv run python -m agentsearch.evals.indexbench --chunks 2000,100000   # latency and build time at scale
```

## Results

Measured 16 Dec 2026 on the CI stack (Apple silicon laptop, Docker; Postgres 17 + pgvector 1.0.0 + pg_textsearch
1.6.1, OpenSearch 3.3.0), fake LLM provider, $0. Retrieval quality is the mean of three runs (spread at most 0.006).
nDCG@10 uses binary relevance; "fast" is RRF recall only, "balanced" adds the MiniLM rerank. Zero ACL leaks in every
cell (company suite: 23 leak cases; legacy: every hit re-checked).

| Suite | Mode | OpenSearch | pg BM25 (pg_textsearch) | pg tsvector fallback |
|---|---|---|---|---|
| company (40 q) | fast nDCG@10 / R@10 | 0.722 / 0.808 | 0.716 (−0.8 %) / 0.807 | 0.714 (−1.2 %) / 0.817 |
| company | balanced nDCG@10 / R@10 | 0.754 / 0.823 | 0.742 (−1.6 %) / 0.817 | 0.759 (+0.7 %) / 0.835 |
| company | R@50 | 0.997 | 0.995 | 0.976 |
| legacy (36 q) | fast nDCG@10 / R@10 | 0.925 / 0.953 | 0.927 (+0.2 %) / 0.953 | 0.924 (−0.1 %) / 0.958 |
| legacy | balanced nDCG@10 / R@10 | 0.955 / 0.972 | 0.959 (+0.4 %) / 0.976 | 0.966 (+1.1 %) / 0.986 |

Gate (pg_textsearch within 2 % relative of OpenSearch on nDCG@10): met in every cell. Fusion stays RRF (the current
fusion); nothing in the eval argued for a change.

Latency (`evals.indexbench`, synthetic tenant from real corpus embeddings, 10 chunks per document, 24 ACL sets, user
sees half; milliseconds, p50 / p95; "search" is a full fast-mode search() including embedding and ACL re-check):

| Size | Backend | recall | search (fast) | build |
|---|---|---|---|---|
| 2 K chunks (small workspace) | OpenSearch | 6.5 / 10.1 | 17.5 / 24.5 | projection 1.1 s |
| | pg BM25 | 11.2 / 95 (one cold outlier; 5.6 / 7.0 on the earlier run) | 22.4 / 107 | backfill 1.8 s |
| | pg tsvector | 10.9 / 27.7 | 22.8 / 44.3 | |
| 100 K chunks | OpenSearch | 8.6 / 14.2 | 20.1 / 31.7 | projection 58 s |
| | pg BM25 | 7.7 / 25.8 | 19.0 / 37.8 | backfill 139 s (no re-embedding) |
| | pg tsvector | 19.6 / 57.1 | 32.6 / 65.4 | |

Before the latency work (same bench), 100 K chunks gave pg BM25 recall 106 / 154 ms and tsvector 434 / 747 ms: under
RLS Postgres would not use the GIN indexes for `@@` (see Design).

## Cutover from OpenSearch (existing install) and rollback

1. Build the Postgres image (`docker build -t agentsearch-postgres:17 deploy/postgres`) and switch the `postgres`
   service to it with `-c shared_preload_libraries=pg_textsearch` (`deploy/prod/compose.yaml` does both). The data
   directory is unchanged (same major version).
2. Create the extensions once (the init script runs only on an empty data directory):
   `psql -U postgres -d agentsearch -c 'CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pg_textsearch;'`
3. Migrate (0036–0038), then `agentsearch index backfill`.
4. Run with `AS_SEARCH_BACKEND=postgres` and `AS_INDEX_BACKENDS=postgres,opensearch` (prod compose default), so
   OpenSearch stays current.
5. Rollback: `AS_SEARCH_BACKEND=opensearch` and restart api/worker; nothing else changes. Old code also runs on the
   new schema (migrations are additive), except that monitors created after the cutover are not in the old
   percolator index; rolling back only `AS_SEARCH_BACKEND` keeps monitors in Postgres.
6. After a clean period: `AS_INDEX_BACKENDS=postgres`, stop the `opensearch` service (frees about 1.3 GB).
