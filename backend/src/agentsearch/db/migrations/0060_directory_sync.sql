-- Directory sync: scheduled pulls of the Google / Entra directory into the identity graph.
--
-- directory_source    per tenant and directory: connection config (secrets sealed like connector secrets) and the
--                     sync schedule (the task_schedule row `directory:<tenant>:<source>` mirrors schedule_cron).
-- directory_sync_run  one row per sync (status, stats, errors): the history behind the admin status API.
-- directory_sync_stage  pages fetched by a run, kept until the run applies them in one transaction, so a worker
--                     killed mid-fetch resumes from the task checkpoint without re-reading finished pages.
-- identity_bump       now honours a transaction-local deferral (GUC agentsearch.defer_epoch): a sync touches
--                     thousands of rows and bumps identity_epoch once, at its end, instead of once per row.
CREATE TABLE directory_source (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  source text NOT NULL CHECK (source IN ('google', 'entra')),
  config jsonb NOT NULL DEFAULT '{}',
  schedule_cron text NOT NULL DEFAULT '0 */6 * * *',
  paused boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, source)
);

CREATE TABLE directory_sync_run (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  source text NOT NULL CHECK (source IN ('google', 'entra')),
  task_id uuid,
  dry_run boolean NOT NULL DEFAULT false,
  status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'completed', 'failed', 'cancelled')),
  stats jsonb NOT NULL DEFAULT '{}',
  errors jsonb NOT NULL DEFAULT '[]',
  started_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);
CREATE INDEX directory_sync_run_recent ON directory_sync_run (tenant_id, source, started_at DESC);

CREATE TABLE directory_sync_stage (
  run_id uuid NOT NULL REFERENCES directory_sync_run(id) ON DELETE CASCADE,
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  kind text NOT NULL CHECK (kind IN ('user', 'group', 'member')),
  group_ext text NOT NULL DEFAULT '',  -- for kind 'member': the group the member was listed under
  ext_id text NOT NULL,
  data jsonb NOT NULL,
  PRIMARY KEY (run_id, kind, group_ext, ext_id)
);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['directory_source', 'directory_sync_run', 'directory_sync_stage']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
      USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
      WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)$p$, t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO as_app', t);
  END LOOP;
END $$;

CREATE OR REPLACE FUNCTION identity_bump(t uuid) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  IF current_setting('agentsearch.defer_epoch', true) = 'on' THEN
    PERFORM set_config('agentsearch.epoch_pending', 'on', true);
    RETURN;
  END IF;
  INSERT INTO identity_epoch (tenant_id, epoch) SELECT t, 1 WHERE EXISTS (SELECT 1 FROM tenant WHERE id = t)
  ON CONFLICT (tenant_id) DO UPDATE SET epoch = identity_epoch.epoch + 1;
END $$;
