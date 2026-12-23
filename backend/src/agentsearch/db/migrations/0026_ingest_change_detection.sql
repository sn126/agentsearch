-- Ingest: change detection before download.
-- document.source_revision: the connector's revision key for the source file (gdrive: hash of md5Checksum,
-- modifiedTime, version, name, mime type and the mapped ACL principals). The backend passes {source_id: revision}
-- to the connector, which skips download/extract/embed for files whose revision is unchanged.
ALTER TABLE document ADD COLUMN IF NOT EXISTS source_revision text;

-- Files the connector could not index (unsupported, too large, export refused, unreadable), keyed by the
-- revision at which that was decided, so an unchanged skipped file is not downloaded again on the next re-list.
CREATE TABLE IF NOT EXISTS connector_skip (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connector_id uuid NOT NULL REFERENCES connector(id) ON DELETE CASCADE,
  source_id text NOT NULL,
  revision text NOT NULL,
  reason text NOT NULL,
  detail text,
  title text,
  uri text,
  content_type text,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, connector_id, source_id)
);
ALTER TABLE connector_skip ENABLE ROW LEVEL SECURITY;
ALTER TABLE connector_skip FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON connector_skip
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
GRANT SELECT, INSERT, UPDATE, DELETE ON connector_skip TO as_app;

-- Per-run ingest counters and phase timings: {listed, downloaded, unchanged, batches, fetch_ms, process_ms}.
ALTER TABLE sync_run ADD COLUMN IF NOT EXISTS stats jsonb NOT NULL DEFAULT '{}';
