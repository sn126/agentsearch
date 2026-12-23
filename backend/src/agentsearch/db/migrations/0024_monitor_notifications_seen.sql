-- In-app monitor notifications: events newer than this are unread for the user (GET /v1/monitors/notifications).
ALTER TABLE app_user ADD COLUMN IF NOT EXISTS monitors_seen_at timestamptz NULL;
CREATE INDEX IF NOT EXISTS monitor_event_monitor_created_idx ON monitor_event (monitor_id, created_at DESC);
