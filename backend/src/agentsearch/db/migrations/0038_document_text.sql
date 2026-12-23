-- Document text in Postgres: each version's extracted text lives in
-- document_version.text (TOAST-compressed), so reads (/v1/documents, extract) no longer need the object store.
-- Rows written before this migration keep text NULL until `agentsearch index backfill` copies their blob; readers
-- fall back to the blob meanwhile. Raw blobs are not deleted here (see docs/data-lifecycle.md).
ALTER TABLE document_version ADD COLUMN text text;
DO $$
BEGIN
  ALTER TABLE document_version ALTER COLUMN text SET COMPRESSION lz4;
EXCEPTION WHEN OTHERS THEN
  RAISE NOTICE 'lz4 TOAST compression unavailable (%), using the default', SQLERRM;
END $$;
