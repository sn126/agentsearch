-- Data lifecycle: erasure requests with receipts, tombstones, retention policies.
-- See agentsearch/lifecycle/ and docs/data-lifecycle.md.
--
-- erasure_request   one request to erase a document or a user (subject access/erasure request). Phase 1 (filing) makes
--                   the subject invisible at once; phase 2 is a task (kind `erasure`) that purges every registered
--                   store and writes the receipt. `subject` holds the clear identifiers only while the purge needs
--                   them and is set to NULL when it completes; `subject_key` (sha256) stays, so a receipt can be
--                   matched to a document or user by whoever knows its id, without the receipt naming it.
-- erasure_tombstone keeps a re-sync from resurrecting an erased document: keyed by sha256 of the source id (never
--                   the id itself), with the content hash of the erased version.
-- retention_policy  per tenant and optionally per connector: days to keep each kind of data (NULL days = forever).

CREATE TABLE erasure_request (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  kind text NOT NULL CHECK (kind IN ('document', 'user')),
  reason text NOT NULL CHECK (reason IN ('source_deleted', 'admin_request', 'retention', 'subject_request')),
  subject_key text NOT NULL,
  subject jsonb,
  state text NOT NULL DEFAULT 'scheduled'
    CHECK (state IN ('scheduled', 'running', 'completed', 'failed', 'cancelled')),
  requested_by uuid,
  requested_at timestamptz NOT NULL DEFAULT now(),
  run_after timestamptz NOT NULL DEFAULT now(),
  due_at timestamptz NOT NULL,
  started_at timestamptz,
  completed_at timestamptz,
  task_id uuid,
  error text,
  receipt jsonb,
  receipt_digest text
);
CREATE UNIQUE INDEX erasure_request_live ON erasure_request (tenant_id, kind, subject_key)
  WHERE state IN ('scheduled', 'running');
CREATE INDEX erasure_request_tenant ON erasure_request (tenant_id, requested_at DESC);
CREATE INDEX erasure_request_open ON erasure_request (due_at) WHERE state IN ('scheduled', 'running');

CREATE TABLE erasure_tombstone (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connector_id uuid NOT NULL REFERENCES connector(id) ON DELETE CASCADE,
  source_key text NOT NULL,
  content_hash text,
  request_id uuid REFERENCES erasure_request(id) ON DELETE SET NULL,
  persistent boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, connector_id, source_key)
);

CREATE TABLE retention_policy (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  kind text NOT NULL CHECK (kind IN ('runs', 'superseded_versions', 'deleted_documents', 'unseen_documents',
                                     'legal_hold')),
  connector_id uuid REFERENCES connector(id) ON DELETE CASCADE,
  days int CHECK (days IS NULL OR days >= 0),
  updated_by uuid,
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX retention_policy_scope ON retention_policy
  (tenant_id, kind, COALESCE(connector_id, '00000000-0000-0000-0000-000000000000'::uuid));

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['erasure_request', 'erasure_tombstone', 'retention_policy']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
      USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
      WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)$p$, t);
  END LOOP;
END $$;
-- Requests are filed and read by tenant admins; the purge itself runs as the system role. No DELETE: receipts stay.
GRANT SELECT, INSERT, UPDATE ON erasure_request TO as_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON erasure_tombstone TO as_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON retention_policy TO as_app;
