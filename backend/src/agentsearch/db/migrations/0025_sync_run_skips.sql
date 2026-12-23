-- Files a connector could not index. docs_skipped now counts those files; documents whose content
-- was unchanged (previously docs_skipped) move to docs_unchanged. skipped = {"reasons": {reason: n},
-- "files": [{source_id, title, reason, detail, uri, content_type}]} (files capped by the sync workflow).
ALTER TABLE sync_run ADD COLUMN IF NOT EXISTS docs_unchanged int NOT NULL DEFAULT 0;
ALTER TABLE sync_run ADD COLUMN IF NOT EXISTS skipped jsonb NOT NULL DEFAULT '{}';
UPDATE sync_run SET docs_unchanged = docs_skipped, docs_skipped = 0 WHERE docs_skipped > 0;
CREATE INDEX IF NOT EXISTS sync_run_connector_started_idx ON sync_run (connector_id, started_at DESC);
