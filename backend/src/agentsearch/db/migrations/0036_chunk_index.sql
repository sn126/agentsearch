-- Postgres ChunkIndex: the search projection of current chunks, written by the projector
-- (agentsearch/index/pg.py) like the OpenSearch index, and rebuilt from chunk + document without re-embedding
-- (`agentsearch index backfill`). Denormalised so every recall query reads one table:
--   dense:   embedding halfvec(384), HNSW (cosine); pgvector iterative scans keep the ACL/tenant filter exact;
--   lexical: tsv (title weight A, text weight B) GIN ranked with ts_rank_cd: the fallback that works everywhere;
--            BM25 via pg_textsearch when the extension exists (migration 0037);
--   title:   title_tsv GIN for the title-match recall list.
-- Visibility: acl_set_id = ANY(acl_visible_sets(P)) as in every Postgres read (acl.visible_clause); search still
-- re-checks every hit against document (acl.readable_docs), so a stale projection can only narrow results.
-- pgvector must exist. The bundled image creates it (deploy/postgres-init.sql); on managed Postgres an admin runs
-- CREATE EXTENSION vector first (IF NOT EXISTS needs no privilege when it is already there).
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE chunk_index (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  chunk_id text NOT NULL,
  doc_id text NOT NULL,
  doc_version int NOT NULL,
  ordinal int NOT NULL,
  connector_id uuid NOT NULL,
  acl_set_id bigint,  -- NULL: visible to nobody
  title text NOT NULL DEFAULT '',
  text text NOT NULL,
  uri text,
  source_updated_at timestamptz,
  embedding halfvec(384) NOT NULL,
  tsv tsvector GENERATED ALWAYS AS (
    setweight(to_tsvector('english'::regconfig, title), 'A') || setweight(to_tsvector('english'::regconfig, text), 'B')
  ) STORED,
  title_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, title)) STORED,
  PRIMARY KEY (tenant_id, chunk_id)
);
CREATE INDEX chunk_index_doc ON chunk_index (tenant_id, doc_id);
CREATE INDEX chunk_index_acl ON chunk_index (tenant_id, acl_set_id);
CREATE INDEX chunk_index_tsv ON chunk_index USING gin (tsv);
CREATE INDEX chunk_index_title ON chunk_index USING gin (title_tsv);
CREATE INDEX chunk_index_embedding ON chunk_index USING hnsw (embedding halfvec_cosine_ops)
  WITH (m = 16, ef_construction = 64);

ALTER TABLE chunk_index ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunk_index FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON chunk_index
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
GRANT SELECT ON chunk_index TO as_app;  -- written only by the projector and the backfill (system role)
