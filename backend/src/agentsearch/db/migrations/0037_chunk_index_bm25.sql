-- BM25 lexical index (pg_textsearch, PostgreSQL licence) when the extension is installed; otherwise nothing, and
-- search ranks chunk_index.tsv with ts_rank_cd. If the extension is installed later, `agentsearch index lexical`
-- (also run by `agentsearch index backfill`) creates this index; the mode is probed at startup (index/pg.py).
-- Title and text in one expression, as OpenSearch's multi_match over title and text.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_textsearch') THEN
    EXECUTE $i$CREATE INDEX IF NOT EXISTS chunk_index_bm25 ON chunk_index
               USING bm25 ((title || ' ' || text)) WITH (text_config = 'english')$i$;
  END IF;
END $$;
