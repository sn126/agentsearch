-- ee/ SIEM export (agentsearch/ee/siem): one cursor per (sink, tenant). The exporter reads access_log
-- rows with seq > last_seq, delivers a batch, and only then advances the cursor (at-least-once; receivers dedupe on
-- tenant_id + seq, which every exported event carries). System role only.
CREATE TABLE siem_cursor (
  sink text NOT NULL,
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  last_seq bigint NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now(),
  last_error text NULL,
  PRIMARY KEY (sink, tenant_id)
);
