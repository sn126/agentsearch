-- Alert state: one row per alert key, used to notify only on changes (fire / resolve).
-- Global table without RLS; only the system role touches it (no grants to as_app).
CREATE TABLE alert_state (
  key text PRIMARY KEY,
  rule text NOT NULL,
  severity text NOT NULL,
  firing boolean NOT NULL,
  message text NOT NULL,
  details jsonb NOT NULL DEFAULT '{}',
  first_fired_at timestamptz,
  last_change_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now()
);
