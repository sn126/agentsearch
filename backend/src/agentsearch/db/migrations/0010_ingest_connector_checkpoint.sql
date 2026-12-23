-- Persist the connector read checkpoint between sync runs (incremental sync).
ALTER TABLE connector ADD COLUMN IF NOT EXISTS checkpoint jsonb;
