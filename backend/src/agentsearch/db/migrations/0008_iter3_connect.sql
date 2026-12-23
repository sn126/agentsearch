-- Connect framework. Expand-only.
-- connector.status has no CHECK constraint, so the new value 'needs_reauth' (OAuth grant revoked) needs no change.
-- The data migration that encrypts existing plaintext connector secrets ("0008_connector_secrets") is Python and
-- runs from `cli migrate` (agentsearch.connectors.secrets.encrypt_existing).

-- "Ask your admin" handoffs: a capability link (hof_..., stored as sha256) to steps someone else must do.
CREATE TABLE connector_handoff (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  token_hash text NOT NULL UNIQUE,
  kind text NOT NULL,
  method text NOT NULL,
  connector_id uuid NULL REFERENCES connector(id) ON DELETE SET NULL,
  requester_user_id uuid NULL,
  requester_email text NOT NULL,
  kind_title text NOT NULL,
  method_label text NOT NULL,
  label text NOT NULL DEFAULT '',
  steps jsonb NOT NULL DEFAULT '[]',
  "values" jsonb NOT NULL DEFAULT '{}',
  note text NULL,
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
  completion_note text NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  completed_at timestamptz NULL
);
CREATE INDEX connector_handoff_tenant_idx ON connector_handoff (tenant_id, created_at DESC);

-- Tenant admins list their own handoffs (RLS); the public token lookup runs as as_system.
ALTER TABLE connector_handoff ENABLE ROW LEVEL SECURITY;
ALTER TABLE connector_handoff FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON connector_handoff
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
GRANT SELECT, INSERT, UPDATE ON connector_handoff TO as_app;

-- Connect, reconnect and disconnect are audited.
ALTER TABLE access_log DROP CONSTRAINT access_log_action_check;
ALTER TABLE access_log ADD CONSTRAINT access_log_action_check
  CHECK (action IN ('search', 'extract', 'chat', 'research', 'run_read', 'monitor_match', 'sign_in',
                    'document_read', 'connector_connected', 'connector_reauth', 'connector_disconnected'));
