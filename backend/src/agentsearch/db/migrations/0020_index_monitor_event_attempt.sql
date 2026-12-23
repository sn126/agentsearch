-- index: webhook delivery backoff needs the time of the last attempt.
ALTER TABLE monitor_event ADD COLUMN IF NOT EXISTS last_attempt_at timestamptz;
CREATE INDEX IF NOT EXISTS monitor_event_undelivered ON monitor_event (created_at) WHERE delivered_at IS NULL;
