-- Durable percolation: a doc version is percolated after the index commit; percolated_version
-- lagging indexed_version marks pending work that survives a projector crash.
ALTER TABLE index_state ADD COLUMN percolated_version int;
UPDATE index_state SET percolated_version = indexed_version;
CREATE INDEX index_state_percolate_pending ON index_state (tenant_id, doc_id)
  WHERE indexed_version IS NOT NULL AND percolated_version IS DISTINCT FROM indexed_version;
