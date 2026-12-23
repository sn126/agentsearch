-- Run reaper (workflows/run_reaper.py): find unfinished runs and open budget reservations cheaply.
CREATE INDEX IF NOT EXISTS run_unfinished_created_idx ON run (created_at) WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS budget_reservation_open_idx ON budget_reservation (created_at) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS budget_reservation_run_idx ON budget_reservation (run_id);
