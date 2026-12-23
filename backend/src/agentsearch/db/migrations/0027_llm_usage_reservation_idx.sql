-- Model layer: the gateway sums a reservation's tokens to enforce the tier's run token cap for
-- unpriced models.
CREATE INDEX IF NOT EXISTS llm_usage_reservation_idx ON llm_usage (reservation_id);
