-- acl_set: deduplicated, content-addressed ACL sets with deny.
--
-- document_acl stays the raw per-document ACL as the connector reported it, now with an effect (allow | deny).
-- acl_set(allow[], deny[]) is derived from it: sorted, deduplicated, allow minus deny, hashed. Documents reference
-- one set through document.acl_set_id (chunks and every derived row reach it through doc_id). A deferred trigger
-- keeps acl_set_id equal to the raw ACL at commit, whatever wrote document_acl.
--
-- Visibility for an effective principal set P (the user's closure keys plus public/domain):
--   (allow ∩ P ≠ ∅) ∧ (deny ∩ P = ∅)            deny wins over allow
-- acl_visible_sets(P) returns the ids of the visible sets; every Postgres read filters with
-- d.acl_set_id = ANY((SELECT acl_visible_sets(P))::bigint[]) and the OpenSearch projection carries the set id.
-- A document with no ACL rows has acl_set_id NULL and is visible to nobody.

ALTER TABLE document_acl ADD COLUMN effect text NOT NULL DEFAULT 'allow' CHECK (effect IN ('allow', 'deny'));

CREATE TABLE acl_set (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  hash text NOT NULL,
  allow text[] NOT NULL,
  deny text[] NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, hash)
);
CREATE INDEX acl_set_allow ON acl_set USING gin (allow);

ALTER TABLE document ADD COLUMN acl_set_id bigint REFERENCES acl_set(id);
CREATE INDEX document_acl_set ON document (tenant_id, acl_set_id);

ALTER TABLE acl_set ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_set FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON acl_set
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
GRANT SELECT, INSERT, DELETE ON acl_set TO as_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO as_app;

-- Canonical form and hash. Both arrays sorted and deduplicated; allow excludes anything denied.
CREATE FUNCTION acl_set_hash(allow text[], deny text[]) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT encode(sha256(convert_to(jsonb_build_object('allow', allow, 'deny', deny)::text, 'UTF8')), 'hex');
$$;

CREATE FUNCTION acl_set_for(t uuid, allow_in text[], deny_in text[]) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
  d text[] := ARRAY(SELECT DISTINCT x FROM unnest(coalesce(deny_in, '{}')) AS x WHERE x IS NOT NULL ORDER BY x);
  a text[] := ARRAY(SELECT DISTINCT x FROM unnest(coalesce(allow_in, '{}')) AS x
                    WHERE x IS NOT NULL AND NOT x = ANY(d) ORDER BY x);
  h text;
  sid bigint;
BEGIN
  IF cardinality(a) = 0 AND cardinality(d) = 0 THEN
    RETURN NULL;
  END IF;
  h := acl_set_hash(a, d);
  SELECT id INTO sid FROM acl_set WHERE tenant_id = t AND hash = h;
  IF sid IS NULL THEN
    INSERT INTO acl_set (tenant_id, hash, allow, deny) VALUES (t, h, a, d)
    ON CONFLICT (tenant_id, hash) DO NOTHING RETURNING id INTO sid;
    IF sid IS NULL THEN
      SELECT id INTO sid FROM acl_set WHERE tenant_id = t AND hash = h;
    END IF;
  END IF;
  RETURN sid;
END $$;

-- Recompute one document's acl_set_id from its raw ACL rows; returns the set id.
CREATE FUNCTION acl_refresh_doc(t uuid, did text) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
  sid bigint;
BEGIN
  sid := acl_set_for(t,
    ARRAY(SELECT principal FROM document_acl WHERE tenant_id = t AND doc_id = did AND effect = 'allow'),
    ARRAY(SELECT principal FROM document_acl WHERE tenant_id = t AND doc_id = did AND effect = 'deny'));
  UPDATE document SET acl_set_id = sid
   WHERE tenant_id = t AND id = did AND acl_set_id IS DISTINCT FROM sid;
  RETURN sid;
END $$;

CREATE FUNCTION document_acl_set_sync() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    PERFORM acl_refresh_doc(OLD.tenant_id, OLD.doc_id);
  ELSE
    PERFORM acl_refresh_doc(NEW.tenant_id, NEW.doc_id);
    IF TG_OP = 'UPDATE' AND (OLD.tenant_id, OLD.doc_id) IS DISTINCT FROM (NEW.tenant_id, NEW.doc_id) THEN
      PERFORM acl_refresh_doc(OLD.tenant_id, OLD.doc_id);
    END IF;
  END IF;
  RETURN NULL;
END $$;
-- Deferred to commit: a writer replacing several rows produces one set, not one per intermediate state.
CREATE CONSTRAINT TRIGGER document_acl_set_sync AFTER INSERT OR UPDATE OR DELETE ON document_acl
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION document_acl_set_sync();

-- R(u): the visible set ids for an effective principal set (RLS scopes it to the current tenant).
CREATE FUNCTION acl_visible_sets(p text[]) RETURNS bigint[] LANGUAGE sql STABLE AS $$
  SELECT coalesce(array_agg(s.id), '{}') FROM acl_set s WHERE s.allow && p AND NOT (s.deny && p);
$$;

-- Backfill / repair for one tenant: recompute every document's set. Returns the number of documents changed.
CREATE FUNCTION acl_backfill_tenant(t uuid) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
  r record;
  n bigint := 0;
BEGIN
  FOR r IN SELECT id, acl_set_id FROM document WHERE tenant_id = t LOOP
    IF acl_refresh_doc(t, r.id) IS DISTINCT FROM r.acl_set_id THEN
      n := n + 1;
    END IF;
  END LOOP;
  RETURN n;
END $$;

-- Sets no document references (left behind by ACL changes). Returns the number removed.
CREATE FUNCTION acl_set_gc(t uuid) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
  n bigint;
BEGIN
  DELETE FROM acl_set s WHERE s.tenant_id = t
    AND NOT EXISTS (SELECT 1 FROM document d WHERE d.tenant_id = t AND d.acl_set_id = s.id);
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;

-- Backfill every tenant's existing documents. Each changed document row fires the outbox trigger, so the
-- projector re-indexes it with its acl_set id.
SELECT acl_backfill_tenant(id) FROM tenant;
