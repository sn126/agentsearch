-- Tamper-evident audit log. access_log becomes the single audit stream: access events
-- (as before) plus admin/config events (target_type, target_id, details), chained per tenant.
--
-- Chain design (docs/security.md "Audit chain"): every row gets a per-tenant `seq`, and at insert time
--   payload_hash = sha256(canonical text of the redactable columns)
--   entry_hash   = sha256(canonical text of the skeleton columns, payload_hash, prev_hash)
-- where prev_hash is the previous row's entry_hash (the tenant's genesis hash for seq 1). The chain therefore covers
-- the STORED payload_hash, not the live payload columns, so erasure (lifecycle.audit_redact) may rewrite the
-- payload columns in place: an UPDATE that changes them sets redacted_at automatically, and the verifier then checks
-- the links of that row but not its content. Skeleton columns and hashes cannot be updated (trigger), and as_app
-- still has no UPDATE or DELETE at all.
--   skeleton (immutable): tenant_id, seq, at, actor_user_id, actor_kind, action, run_id, payload_hash, prev_hash
--   payload (redactable): actor_email, actor_label, key_id, query, doc_ids, denied_count, request_id, target_type,
--                         target_id, details
-- Canonical text: each field as '<length>:<text>' or '~' for NULL, concatenated in the order above; `at` as UTC
-- 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"', doc_ids as array_to_json(...)::text, details as jsonb::text.
-- Deleting rows (retention, tenant erasure) moves the tenant's pruned anchor forward (pruned_seq, pruned_hash), so
-- the verifier can tell retention from tampering: rows must be contiguous from pruned_seq + 1 to the head.

ALTER TABLE access_log
  ALTER COLUMN actor_user_id DROP NOT NULL,
  ADD COLUMN seq bigint,
  ADD COLUMN target_type text NULL,
  ADD COLUMN target_id text NULL,
  ADD COLUMN details jsonb NULL,
  ADD COLUMN payload_hash text,
  ADD COLUMN prev_hash text,
  ADD COLUMN entry_hash text,
  ADD COLUMN redacted_at timestamptz NULL,
  ADD COLUMN redaction_reason text NULL;

-- Admin events come from operators, SCIM clients and the system as well as users.
ALTER TABLE access_log DROP CONSTRAINT access_log_actor_kind_check;
ALTER TABLE access_log ADD CONSTRAINT access_log_actor_kind_check
  CHECK (actor_kind IN ('human', 'service', 'operator', 'scim', 'system'));
-- The action vocabulary is owned by audit.ACTIONS (other lanes add actions without a migration).
ALTER TABLE access_log DROP CONSTRAINT access_log_action_check;
ALTER TABLE access_log ADD CONSTRAINT access_log_action_check CHECK (action ~ '^[a-z][a-z0-9_.]{1,63}$');

CREATE TABLE audit_chain_head (
  tenant_id uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  seq bigint NOT NULL,
  head_hash text NOT NULL,
  pruned_seq bigint NOT NULL DEFAULT 0,
  pruned_hash text NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);
-- Daily anchors (workflows/audit_anchor.py): the head of each tenant's chain, also logged and exported to the SIEM,
-- so a rewrite of the whole chain by someone with database access is detectable against an external copy.
CREATE TABLE audit_anchor (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  seq bigint NOT NULL,
  entry_hash text NOT NULL,
  at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_anchor_tenant_idx ON audit_anchor (tenant_id, seq);
ALTER TABLE audit_anchor ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_anchor FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON audit_anchor
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
GRANT SELECT ON audit_anchor TO as_app;
GRANT SELECT ON audit_chain_head TO as_app;  -- no RLS: every query filters tenant_id (the verifier, the admin API)

CREATE FUNCTION audit_f(t text) RETURNS text LANGUAGE sql IMMUTABLE AS
$$ SELECT CASE WHEN t IS NULL THEN '~' ELSE length(t)::text || ':' || t END $$;

CREATE FUNCTION audit_genesis(tid uuid) RETURNS text LANGUAGE sql IMMUTABLE AS
$$ SELECT encode(sha256(convert_to('agentsearch-audit-genesis:' || tid::text, 'UTF8')), 'hex') $$;

CREATE FUNCTION audit_payload_hash(r access_log) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT encode(sha256(convert_to(
    audit_f(r.actor_email) || audit_f(r.actor_label) || audit_f(r.key_id::text) || audit_f(r.query)
    || audit_f(array_to_json(r.doc_ids)::text) || audit_f(r.denied_count::text) || audit_f(r.request_id)
    || audit_f(r.target_type) || audit_f(r.target_id) || audit_f(r.details::text), 'UTF8')), 'hex')
$$;

CREATE FUNCTION audit_entry_hash(r access_log) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT encode(sha256(convert_to(
    audit_f(r.tenant_id::text) || audit_f(r.seq::text)
    || audit_f(to_char(r.at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
    || audit_f(r.actor_user_id::text) || audit_f(r.actor_kind) || audit_f(r.action) || audit_f(r.run_id::text)
    || audit_f(r.payload_hash) || audit_f(r.prev_hash), 'UTF8')), 'hex')
$$;

-- Backfill: chain the existing rows per tenant in id order.
DO $$
DECLARE r access_log; cur_tid uuid := NULL; s bigint; h text;
BEGIN
  FOR r IN SELECT * FROM access_log ORDER BY tenant_id, id LOOP
    IF cur_tid IS DISTINCT FROM r.tenant_id THEN
      IF cur_tid IS NOT NULL THEN
        INSERT INTO audit_chain_head (tenant_id, seq, head_hash, pruned_hash)
          VALUES (cur_tid, s, h, audit_genesis(cur_tid));
      END IF;
      cur_tid := r.tenant_id; s := 0; h := audit_genesis(r.tenant_id);
    END IF;
    s := s + 1;
    r.seq := s; r.prev_hash := h;
    r.payload_hash := audit_payload_hash(r);
    r.entry_hash := audit_entry_hash(r);
    h := r.entry_hash;
    UPDATE access_log SET seq = r.seq, prev_hash = r.prev_hash, payload_hash = r.payload_hash,
      entry_hash = r.entry_hash WHERE id = r.id;
  END LOOP;
  IF cur_tid IS NOT NULL THEN
    INSERT INTO audit_chain_head (tenant_id, seq, head_hash, pruned_hash)
      VALUES (cur_tid, s, h, audit_genesis(cur_tid));
  END IF;
END $$;

ALTER TABLE access_log ALTER COLUMN seq SET NOT NULL, ALTER COLUMN payload_hash SET NOT NULL,
  ALTER COLUMN prev_hash SET NOT NULL, ALTER COLUMN entry_hash SET NOT NULL;
CREATE UNIQUE INDEX access_log_tenant_seq_idx ON access_log (tenant_id, seq);
CREATE INDEX access_log_target_idx ON access_log (tenant_id, target_type, target_id) WHERE target_type IS NOT NULL;

-- Runs after access_log_actor_snapshot (same-event triggers fire in name order), so the snapshot is hashed.
-- SECURITY DEFINER: as_app has no write grant on audit_chain_head; this function is its only writer on insert.
CREATE FUNCTION access_log_chain() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE s bigint; h text;
BEGIN
  INSERT INTO audit_chain_head (tenant_id, seq, head_hash, pruned_hash)
    VALUES (NEW.tenant_id, 0, audit_genesis(NEW.tenant_id), audit_genesis(NEW.tenant_id)) ON CONFLICT DO NOTHING;
  SELECT seq, head_hash INTO s, h FROM audit_chain_head WHERE tenant_id = NEW.tenant_id FOR UPDATE;
  NEW.seq := s + 1;
  NEW.prev_hash := h;
  NEW.redacted_at := NULL;
  NEW.redaction_reason := NULL;
  NEW.payload_hash := audit_payload_hash(NEW);
  NEW.entry_hash := audit_entry_hash(NEW);
  UPDATE audit_chain_head SET seq = NEW.seq, head_hash = NEW.entry_hash, updated_at = now()
    WHERE tenant_id = NEW.tenant_id;
  RETURN NEW;
END $$;
CREATE TRIGGER access_log_zz_chain BEFORE INSERT ON access_log FOR EACH ROW EXECUTE FUNCTION access_log_chain();

-- Redaction in place (erasure): payload columns may change and the row is then marked redacted; the skeleton and
-- the hashes may not change.
CREATE FUNCTION access_log_guard_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id OR NEW.seq IS DISTINCT FROM OLD.seq
     OR NEW.at IS DISTINCT FROM OLD.at OR NEW.actor_user_id IS DISTINCT FROM OLD.actor_user_id
     OR NEW.actor_kind IS DISTINCT FROM OLD.actor_kind OR NEW.action IS DISTINCT FROM OLD.action
     OR NEW.run_id IS DISTINCT FROM OLD.run_id OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
     OR NEW.prev_hash IS DISTINCT FROM OLD.prev_hash OR NEW.entry_hash IS DISTINCT FROM OLD.entry_hash THEN
    RAISE EXCEPTION 'access_log: only the payload columns of an audit row can be changed (redaction)'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF (NEW.actor_email, NEW.actor_label, NEW.key_id, NEW.query, NEW.doc_ids, NEW.denied_count, NEW.request_id,
      NEW.target_type, NEW.target_id, NEW.details::text)
     IS DISTINCT FROM (OLD.actor_email, OLD.actor_label, OLD.key_id, OLD.query, OLD.doc_ids, OLD.denied_count,
                       OLD.request_id, OLD.target_type, OLD.target_id, OLD.details::text) THEN
    NEW.redacted_at := COALESCE(NEW.redacted_at, OLD.redacted_at, now());
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER access_log_guard_update BEFORE UPDATE ON access_log FOR EACH ROW
  EXECUTE FUNCTION access_log_guard_update();

-- Deletions (retention, erasure of a whole tenant) advance the pruned anchor.
CREATE FUNCTION access_log_prune_anchor() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
  SET search_path = public AS $$
BEGIN
  UPDATE audit_chain_head SET pruned_seq = OLD.seq, pruned_hash = OLD.entry_hash, updated_at = now()
    WHERE tenant_id = OLD.tenant_id AND pruned_seq < OLD.seq;
  RETURN OLD;
END $$;
CREATE TRIGGER access_log_prune_anchor AFTER DELETE ON access_log FOR EACH ROW
  EXECUTE FUNCTION access_log_prune_anchor();
