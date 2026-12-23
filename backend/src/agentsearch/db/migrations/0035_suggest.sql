-- Autocomplete (GET /v1/suggest, chat fast path): document titles by substring and the user's own recent questions.
-- pg_trgm ships with PostgreSQL (contrib) and is available on RDS, Cloud SQL and Azure Database for PostgreSQL; it is
-- a trusted extension, so a database owner without superuser can create it too.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- `lower(title) LIKE '%brack%'` (and the word-start regex) use this index for terms of three or more characters.
-- Every query that uses it also applies the acl_set visibility predicate (acl.visible_clause) and RLS.
CREATE INDEX IF NOT EXISTS document_title_trgm ON document USING gin (lower(title) gin_trgm_ops) WHERE NOT deleted;

-- the caller's own recent chat questions, newest first
CREATE INDEX IF NOT EXISTS run_user_recent ON run (tenant_id, user_id, created_at DESC) WHERE kind = 'chat';
