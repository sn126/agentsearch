-- agentsearch initial schema.

CREATE TABLE tenant (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name text NOT NULL UNIQUE,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_key (
  key_hash text PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  user_id uuid NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE app_user (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  email text NOT NULL,
  display_name text,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, email)
);

CREATE TABLE group_membership (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  group_name text NOT NULL,
  user_email text NOT NULL,
  PRIMARY KEY (tenant_id, group_name, user_email)
);
CREATE INDEX ON group_membership (tenant_id, user_email);

CREATE TABLE connector (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  kind text NOT NULL CHECK (kind IN ('files', 'gdrive')),
  name text NOT NULL,
  config jsonb NOT NULL DEFAULT '{}',
  schedule_cron text,
  status text NOT NULL DEFAULT 'active',
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE sync_run (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  connector_id uuid NOT NULL REFERENCES connector(id) ON DELETE CASCADE,
  workflow_id text NOT NULL,
  status text NOT NULL DEFAULT 'running',
  docs_upserted int NOT NULL DEFAULT 0,
  docs_skipped int NOT NULL DEFAULT 0,
  docs_deleted int NOT NULL DEFAULT 0,
  errors jsonb NOT NULL DEFAULT '[]',
  started_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);

CREATE TABLE document (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  id text NOT NULL,
  connector_id uuid NOT NULL REFERENCES connector(id) ON DELETE CASCADE,
  source_id text NOT NULL,
  title text NOT NULL DEFAULT '',
  uri text,
  version int NOT NULL DEFAULT 1,
  content_hash text NOT NULL,
  source_updated_at timestamptz,
  raw_ref text,
  deleted boolean NOT NULL DEFAULT false,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id)
);
CREATE INDEX ON document (tenant_id, connector_id);

CREATE TABLE document_acl (
  tenant_id uuid NOT NULL,
  doc_id text NOT NULL,
  principal text NOT NULL,
  PRIMARY KEY (tenant_id, doc_id, principal),
  FOREIGN KEY (tenant_id, doc_id) REFERENCES document(tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX ON document_acl (tenant_id, principal);

CREATE TABLE document_version (
  tenant_id uuid NOT NULL,
  doc_id text NOT NULL,
  version int NOT NULL,
  content_hash text NOT NULL,
  raw_ref text,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, doc_id, version),
  FOREIGN KEY (tenant_id, doc_id) REFERENCES document(tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE chunk (
  tenant_id uuid NOT NULL,
  doc_id text NOT NULL,
  doc_version int NOT NULL,
  ordinal int NOT NULL,
  chunk_id text NOT NULL,
  text text NOT NULL,
  embedding real[] NOT NULL,
  PRIMARY KEY (tenant_id, doc_id, doc_version, ordinal),
  FOREIGN KEY (tenant_id, doc_id) REFERENCES document(tenant_id, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX ON chunk (tenant_id, chunk_id);

CREATE TABLE outbox (
  id bigserial PRIMARY KEY,
  tenant_id uuid NOT NULL,
  kind text NOT NULL DEFAULT 'doc',
  doc_id text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  processed_at timestamptz
);
CREATE INDEX outbox_pending ON outbox (id) WHERE processed_at IS NULL;

CREATE TABLE index_state (
  tenant_id uuid NOT NULL,
  doc_id text NOT NULL,
  indexed_version int,
  acl_hash text,
  indexed_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, doc_id)
);

CREATE TABLE chat_session (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  user_id uuid NOT NULL,
  title text NOT NULL DEFAULT '',
  active_run_id uuid,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE run (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  user_id uuid NOT NULL,
  kind text NOT NULL CHECK (kind IN ('chat', 'research')),
  session_id uuid REFERENCES chat_session(id) ON DELETE CASCADE,
  parent_run_id uuid,
  tier text NOT NULL,
  status text NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
  input jsonb NOT NULL,
  output jsonb,
  basis jsonb,
  cost_usd numeric(12, 6) NOT NULL DEFAULT 0,
  error text,
  index_generation text,
  workflow_id text,
  created_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);
CREATE INDEX ON run (tenant_id, session_id, created_at);

CREATE TABLE run_retrieval (
  tenant_id uuid NOT NULL,
  run_id uuid NOT NULL REFERENCES run(id) ON DELETE CASCADE,
  chunk_id text NOT NULL,
  role text NOT NULL CHECK (role IN ('candidate', 'cited')),
  doc_id text NOT NULL,
  doc_version int NOT NULL,
  PRIMARY KEY (tenant_id, run_id, chunk_id, role)
);

CREATE TABLE run_event (
  tenant_id uuid NOT NULL,
  run_id uuid NOT NULL REFERENCES run(id) ON DELETE CASCADE,
  seq int NOT NULL,
  type text NOT NULL,
  data jsonb NOT NULL,
  ts timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, run_id, seq)
);

CREATE TABLE budget (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  scope text NOT NULL,
  period text NOT NULL,
  limit_usd numeric(12, 6) NOT NULL,
  reserved_usd numeric(12, 6) NOT NULL DEFAULT 0,
  spent_usd numeric(12, 6) NOT NULL DEFAULT 0,
  absorbed_usd numeric(12, 6) NOT NULL DEFAULT 0,
  PRIMARY KEY (tenant_id, scope, period)
);

CREATE TABLE budget_reservation (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  run_id uuid NOT NULL,
  user_id uuid NOT NULL,
  period text NOT NULL,
  scopes text[] NOT NULL,
  tier text NOT NULL,
  amount_usd numeric(12, 6) NOT NULL,
  spent_usd numeric(12, 6) NOT NULL DEFAULT 0,
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'settled', 'released')),
  created_at timestamptz NOT NULL DEFAULT now(),
  closed_at timestamptz
);

CREATE TABLE monitor (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  user_id uuid NOT NULL,
  query text NOT NULL,
  webhook_url text,
  active boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE monitor_event (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  monitor_id uuid NOT NULL REFERENCES monitor(id) ON DELETE CASCADE,
  doc_id text NOT NULL,
  doc_version int NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  delivered_at timestamptz,
  attempts int NOT NULL DEFAULT 0,
  last_error text,
  UNIQUE (tenant_id, monitor_id, doc_id, doc_version)
);

CREATE TABLE verification (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  run_id uuid NOT NULL,
  doc_id text NOT NULL,
  outcome text NOT NULL CHECK (outcome IN ('ok', 'denied', 'missing', 'changed', 'unsupported', 'error')),
  created_at timestamptz NOT NULL DEFAULT now()
);

-- Outbox triggers: the only writer of outbox.
CREATE FUNCTION outbox_enqueue() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  r record;
BEGIN
  IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
  IF TG_TABLE_NAME = 'document' THEN
    INSERT INTO outbox (tenant_id, doc_id) VALUES (r.tenant_id, r.id);
  ELSE
    INSERT INTO outbox (tenant_id, doc_id) VALUES (r.tenant_id, r.doc_id);
  END IF;
  PERFORM pg_notify('outbox', '');
  RETURN NULL;
END $$;

CREATE TRIGGER document_outbox AFTER INSERT OR UPDATE OR DELETE ON document
  FOR EACH ROW EXECUTE FUNCTION outbox_enqueue();
CREATE TRIGGER document_acl_outbox AFTER INSERT OR UPDATE OR DELETE ON document_acl
  FOR EACH ROW EXECUTE FUNCTION outbox_enqueue();
CREATE TRIGGER chunk_outbox AFTER INSERT OR UPDATE OR DELETE ON chunk
  FOR EACH ROW EXECUTE FUNCTION outbox_enqueue();

-- RLS on every tenant-scoped table.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['app_user', 'group_membership', 'connector', 'sync_run', 'document', 'document_acl',
    'document_version', 'chunk', 'outbox', 'index_state', 'chat_session', 'run', 'run_retrieval', 'run_event',
    'budget', 'budget_reservation', 'monitor', 'monitor_event', 'verification']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
      USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
      WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)$p$, t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO as_app', t);
  END LOOP;
END $$;

GRANT SELECT ON tenant, api_key TO as_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO as_app;
