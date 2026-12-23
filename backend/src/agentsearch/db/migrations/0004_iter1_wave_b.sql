-- Access log and service accounts.

-- ---------------------------------------------------------------- service accounts
ALTER TABLE app_user
  ADD COLUMN kind text NOT NULL DEFAULT 'human' CHECK (kind IN ('human', 'service')),
  ADD COLUMN monthly_budget_usd numeric(12, 6) NULL,
  ADD COLUMN scopes text[] NOT NULL DEFAULT '{*}';
-- A service account can never be an admin.
ALTER TABLE app_user ADD CONSTRAINT app_user_service_not_admin CHECK (kind = 'human' OR role = 'member');

ALTER TABLE api_key ADD COLUMN scopes text[] NOT NULL DEFAULT '{*}';

-- The request that started a run, so the audit row written at completion can name them.
ALTER TABLE run ADD COLUMN key_id uuid, ADD COLUMN request_id text;

-- ---------------------------------------------------------------- access log
CREATE TABLE access_log (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  at timestamptz NOT NULL DEFAULT now(),
  actor_user_id uuid NOT NULL,
  actor_kind text NOT NULL CHECK (actor_kind IN ('human', 'service')),
  key_id uuid,
  action text NOT NULL CHECK (action IN ('search', 'extract', 'chat', 'research', 'run_read', 'monitor_match')),
  query text,
  run_id uuid,
  doc_ids text[] NOT NULL DEFAULT '{}',
  denied_count int NOT NULL DEFAULT 0,
  request_id text
);
CREATE INDEX access_log_tenant_at_idx ON access_log (tenant_id, at);
CREATE INDEX access_log_actor_idx ON access_log (tenant_id, actor_user_id, id DESC);
CREATE INDEX access_log_docs_idx ON access_log USING gin (doc_ids);
CREATE INDEX access_log_at_idx ON access_log (at);

ALTER TABLE access_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE access_log FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON access_log
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
-- Append-only for the application role: no UPDATE, no DELETE. Retention runs as as_system.
GRANT SELECT, INSERT ON access_log TO as_app;
