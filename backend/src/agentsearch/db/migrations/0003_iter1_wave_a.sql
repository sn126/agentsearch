-- Operator-approved file roots, connector pause/delete, per-model LLM usage.

ALTER TABLE tenant ADD COLUMN allowed_file_roots text[] NOT NULL DEFAULT '{}';

ALTER TABLE connector ADD COLUMN paused boolean NOT NULL DEFAULT false;

-- One row per metered LLM call (written by the gateway), so the operator can report spend by model.
CREATE TABLE llm_usage (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  reservation_id uuid,
  run_id uuid,
  period text NOT NULL,
  model text NOT NULL,
  input_tokens bigint NOT NULL DEFAULT 0,
  output_tokens bigint NOT NULL DEFAULT 0,
  cost_usd numeric(14, 8) NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX llm_usage_period_idx ON llm_usage (period, model);
CREATE INDEX llm_usage_tenant_idx ON llm_usage (tenant_id, period);
ALTER TABLE llm_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE llm_usage FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON llm_usage
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
GRANT SELECT, INSERT ON llm_usage TO as_app;

-- Run costs are summed per tenant and month for operator reports.
CREATE INDEX IF NOT EXISTS run_tenant_created_idx ON run (tenant_id, created_at);
