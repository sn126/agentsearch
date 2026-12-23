-- Postgres task substrate (replaces Temporal). See agentsearch/tasks/.
--
-- task: one unit of durable work (a chat or research run, a connector sync, a scheduled job). Workers claim
-- queued rows with FOR UPDATE SKIP LOCKED and hold a lease they renew by heartbeat; a lease that expires is
-- retried (or, past deadline_at, finalized as timed out) by whichever worker sweeps first. `attempts` doubles as
-- the fencing token: a worker that lost its lease can no longer complete the row.
CREATE TABLE task (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE,  -- NULL: a deployment-wide (system) task
  kind text NOT NULL,
  queue text NOT NULL,
  state text NOT NULL DEFAULT 'queued'
    CHECK (state IN ('queued', 'running', 'completed', 'failed', 'cancelled', 'timed_out')),
  priority int NOT NULL DEFAULT 0,
  payload jsonb NOT NULL DEFAULT '{}',
  result jsonb,
  error text,
  checkpoint jsonb,  -- handler state saved between steps; a retried attempt resumes from it
  idempotency_key text UNIQUE,  -- enqueueing the same key again returns the existing task (forever)
  singleton_key text,  -- at most one queued/running task per key (e.g. one sync per connector)
  attempts int NOT NULL DEFAULT 0,
  max_attempts int NOT NULL DEFAULT 3,
  run_after timestamptz NOT NULL DEFAULT now(),  -- not claimable before this (retry backoff)
  deadline_at timestamptz,  -- past this the task is finalized as timed out (never silently dropped)
  lease_until timestamptz,
  heartbeat_at timestamptz,
  worker_id text,
  cancel_requested_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  started_at timestamptz,
  finished_at timestamptz
);
CREATE UNIQUE INDEX task_singleton_active ON task (singleton_key)
  WHERE singleton_key IS NOT NULL AND state IN ('queued', 'running');
CREATE INDEX task_ready ON task (queue, priority DESC, run_after) WHERE state = 'queued';
CREATE INDEX task_lease ON task (lease_until) WHERE state = 'running';
CREATE INDEX task_finished ON task (finished_at) WHERE state NOT IN ('queued', 'running');
CREATE INDEX task_tenant ON task (tenant_id, created_at);

-- Cron schedules. Firing locks due rows FOR UPDATE SKIP LOCKED and inserts a task keyed
-- `sched:<id>:<fire time>`, so with N workers each fire happens exactly once.
CREATE TABLE task_schedule (
  id text PRIMARY KEY,
  tenant_id uuid REFERENCES tenant(id) ON DELETE CASCADE,  -- NULL: a deployment-wide schedule
  kind text NOT NULL,
  payload jsonb NOT NULL DEFAULT '{}',
  cron text NOT NULL,
  paused boolean NOT NULL DEFAULT false,
  next_fire_at timestamptz NOT NULL,
  last_fired_at timestamptz,
  last_task_id uuid,
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX task_schedule_due ON task_schedule (next_fire_at) WHERE NOT paused;

-- Tenant rows are visible to the application role under RLS (the API enqueues a run in the same transaction
-- that creates it, and cancels through it); system rows (tenant_id NULL) only to the system role, which the
-- worker uses to claim and sweep. Handlers touch tenant data through tenant_conn as before.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['task', 'task_schedule']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
      USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
      WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)$p$, t);
  END LOOP;
END $$;
GRANT SELECT, INSERT, UPDATE ON task TO as_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON task_schedule TO as_app;

-- The run reaper finds sync runs left `running` by a dead worker (or by Temporal at the cutover).
CREATE INDEX IF NOT EXISTS sync_run_running_idx ON sync_run (started_at) WHERE status = 'running';
