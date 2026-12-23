-- Identity graph. Tenant-scoped with RLS.
--
-- principal          one user, group or external (referenced but not enumerated) principal. `key` is the canonical
--                    ACL string the principal grants: user:<email>, group:<email|name>, group:entra:<object id>.
-- principal_alias    per-source mapping: (source, external_id) -> principal (Google id, Entra object id, SCIM id),
--                    optionally with an extra ACL key the principal also answers to (UPN vs mail, group aliases).
-- principal_membership  nested membership edges group <- member, one row per asserting source (local, scim,
--                    google, entra). An edge exists while any source asserts it.
-- principal_closure  materialised transitive closure (member, ancestor), self rows included, maintained
--                    incrementally by triggers on principal_membership. Cycles are allowed and terminate.
-- identity_epoch     per-tenant counter bumped on every closure/state/alias change: the in-process principal
--                    cache is valid while the epoch is unchanged.
-- The legacy flat group_membership (sign-in claims, tenant admin, CLI) is mirrored into the graph as source
-- 'local' by a trigger, so its writers are unchanged.

CREATE TABLE principal (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind text NOT NULL CHECK (kind IN ('user', 'group', 'external')),
  key text NOT NULL,
  source text NOT NULL,
  display_name text,
  state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'inactive')),
  attrs jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, key)
);
CREATE INDEX principal_tenant_kind ON principal (tenant_id, kind);

CREATE TABLE principal_alias (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  principal_id bigint NOT NULL REFERENCES principal(id) ON DELETE CASCADE,
  source text NOT NULL,
  external_id text NOT NULL,
  key text,
  PRIMARY KEY (tenant_id, source, external_id)
);
CREATE INDEX principal_alias_principal ON principal_alias (principal_id);
CREATE UNIQUE INDEX principal_alias_key ON principal_alias (tenant_id, key) WHERE key IS NOT NULL;

CREATE TABLE principal_membership (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  group_id bigint NOT NULL REFERENCES principal(id) ON DELETE CASCADE,
  member_id bigint NOT NULL REFERENCES principal(id) ON DELETE CASCADE,
  source text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, group_id, member_id, source),
  CHECK (group_id <> member_id)
);
CREATE INDEX principal_membership_member ON principal_membership (tenant_id, member_id);

CREATE TABLE principal_closure (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  member_id bigint NOT NULL REFERENCES principal(id) ON DELETE CASCADE,
  ancestor_id bigint NOT NULL REFERENCES principal(id) ON DELETE CASCADE,
  PRIMARY KEY (tenant_id, member_id, ancestor_id)
);
CREATE INDEX principal_closure_ancestor ON principal_closure (tenant_id, ancestor_id);

CREATE TABLE identity_epoch (
  tenant_id uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  epoch bigint NOT NULL DEFAULT 0
);

-- (No-op while the tenant itself is being deleted: its rows cascade and nothing is left to cache.)
CREATE FUNCTION identity_bump(t uuid) RETURNS void LANGUAGE sql AS $$
  INSERT INTO identity_epoch (tenant_id, epoch) SELECT t, 1 WHERE EXISTS (SELECT 1 FROM tenant WHERE id = t)
  ON CONFLICT (tenant_id) DO UPDATE SET epoch = identity_epoch.epoch + 1;
$$;

-- Self row for every principal: closure joins then need no special case for the edge endpoints.
CREATE FUNCTION principal_self_closure() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO principal_closure (tenant_id, member_id, ancestor_id) VALUES (NEW.tenant_id, NEW.id, NEW.id)
  ON CONFLICT DO NOTHING;
  RETURN NULL;
END $$;
CREATE TRIGGER principal_self_closure AFTER INSERT ON principal
  FOR EACH ROW EXECUTE FUNCTION principal_self_closure();

CREATE FUNCTION principal_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    PERFORM identity_bump(OLD.tenant_id);
  ELSIF TG_OP = 'INSERT' OR NEW.key IS DISTINCT FROM OLD.key OR NEW.state IS DISTINCT FROM OLD.state THEN
    PERFORM identity_bump(NEW.tenant_id);
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER principal_changed AFTER INSERT OR UPDATE OR DELETE ON principal
  FOR EACH ROW EXECUTE FUNCTION principal_changed();

CREATE FUNCTION principal_alias_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM identity_bump(CASE WHEN TG_OP = 'DELETE' THEN OLD.tenant_id ELSE NEW.tenant_id END);
  RETURN NULL;
END $$;
CREATE TRIGGER principal_alias_changed AFTER INSERT OR UPDATE OR DELETE ON principal_alias
  FOR EACH ROW EXECUTE FUNCTION principal_alias_changed();

-- Recompute the closure rows of `members` from the edges (recursive, UNION terminates on cycles).
CREATE FUNCTION closure_recompute(t uuid, members bigint[]) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  DELETE FROM principal_closure c
   WHERE c.tenant_id = t AND c.member_id = ANY(members) AND c.member_id <> c.ancestor_id;
  INSERT INTO principal_closure (tenant_id, member_id, ancestor_id)
  WITH RECURSIVE up(m, a) AS (
    SELECT m, m FROM unnest(members) AS m
    UNION
    SELECT up.m, e.group_id FROM up JOIN principal_membership e ON e.tenant_id = t AND e.member_id = up.a
  )
  SELECT t, up.m, up.a FROM up JOIN principal p ON p.id = up.m
  ON CONFLICT DO NOTHING;
END $$;

-- Incremental maintenance. Insert of edge (g <- m): every descendant of m (m included) gains every ancestor of g
-- (g included). Delete: the descendants of m are recomputed from the remaining edges (a path may survive).
CREATE FUNCTION membership_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  aff bigint[];
BEGIN
  IF TG_OP = 'INSERT' THEN
    INSERT INTO principal_closure (tenant_id, member_id, ancestor_id)
    SELECT NEW.tenant_id, d.member_id, a.ancestor_id
      FROM principal_closure d, principal_closure a
     WHERE d.tenant_id = NEW.tenant_id AND d.ancestor_id = NEW.member_id
       AND a.tenant_id = NEW.tenant_id AND a.member_id = NEW.group_id
    ON CONFLICT DO NOTHING;
    PERFORM identity_bump(NEW.tenant_id);
    RETURN NULL;
  END IF;
  -- DELETE: an edge still asserted by another source keeps the closure as is.
  IF EXISTS (SELECT 1 FROM principal_membership e WHERE e.tenant_id = OLD.tenant_id
             AND e.group_id = OLD.group_id AND e.member_id = OLD.member_id) THEN
    RETURN NULL;
  END IF;
  SELECT array_agg(c.member_id) INTO aff FROM principal_closure c
   WHERE c.tenant_id = OLD.tenant_id AND c.ancestor_id = OLD.member_id;
  IF aff IS NOT NULL THEN
    PERFORM closure_recompute(OLD.tenant_id, aff);
  END IF;
  PERFORM identity_bump(OLD.tenant_id);
  RETURN NULL;
END $$;
CREATE TRIGGER membership_closure AFTER INSERT OR DELETE ON principal_membership
  FOR EACH ROW EXECUTE FUNCTION membership_closure();

-- Full rebuild for one tenant (backfill, repair, verification of the incremental path).
CREATE FUNCTION closure_rebuild(t uuid) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
  ids bigint[];
  n bigint;
BEGIN
  SELECT array_agg(id) INTO ids FROM principal WHERE tenant_id = t;
  IF ids IS NULL THEN RETURN 0; END IF;
  INSERT INTO principal_closure (tenant_id, member_id, ancestor_id)
  SELECT t, i, i FROM unnest(ids) AS i ON CONFLICT DO NOTHING;
  PERFORM closure_recompute(t, ids);
  PERFORM identity_bump(t);
  SELECT count(*) INTO n FROM principal_closure WHERE tenant_id = t;
  RETURN n;
END $$;

-- Mirror of the legacy flat group_membership (source 'local'): user:<email> is a member of group:<name>.
CREATE FUNCTION principal_ensure(t uuid, k text, kd text, src text) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
  pid bigint;
BEGIN
  SELECT id INTO pid FROM principal WHERE tenant_id = t AND key = k;
  IF pid IS NULL THEN
    SELECT principal_id INTO pid FROM principal_alias WHERE tenant_id = t AND key = k;
  END IF;
  IF pid IS NULL THEN
    INSERT INTO principal (tenant_id, kind, key, source) VALUES (t, kd, k, src)
    ON CONFLICT (tenant_id, key) DO NOTHING RETURNING id INTO pid;
    IF pid IS NULL THEN
      SELECT id INTO pid FROM principal WHERE tenant_id = t AND key = k;
    END IF;
  END IF;
  RETURN pid;
END $$;

-- The principal answering to an ACL key: its own key, else an alias key (a directory may have adopted it).
CREATE FUNCTION principal_lookup(t uuid, k text) RETURNS bigint LANGUAGE sql STABLE AS $$
  SELECT id FROM (SELECT id FROM principal WHERE tenant_id = t AND key = k
                  UNION ALL SELECT principal_id FROM principal_alias WHERE tenant_id = t AND key = k) x LIMIT 1;
$$;

CREATE FUNCTION group_membership_mirror() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  g bigint;
  m bigint;
BEGIN
  IF TG_OP IN ('DELETE', 'UPDATE') THEN
    DELETE FROM principal_membership e
     WHERE e.tenant_id = OLD.tenant_id AND e.source = 'local'
       AND e.group_id = principal_lookup(OLD.tenant_id, 'group:' || OLD.group_name)
       AND e.member_id = principal_lookup(OLD.tenant_id, 'user:' || lower(OLD.user_email));
  END IF;
  IF TG_OP IN ('INSERT', 'UPDATE') THEN
    g := principal_ensure(NEW.tenant_id, 'group:' || NEW.group_name, 'group', 'local');
    m := principal_ensure(NEW.tenant_id, 'user:' || lower(NEW.user_email), 'user', 'local');
    IF g <> m THEN
      INSERT INTO principal_membership (tenant_id, group_id, member_id, source)
      VALUES (NEW.tenant_id, g, m, 'local') ON CONFLICT DO NOTHING;
    END IF;
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER group_membership_mirror AFTER INSERT OR UPDATE OR DELETE ON group_membership
  FOR EACH ROW EXECUTE FUNCTION group_membership_mirror();

-- Every account is a user principal.
CREATE FUNCTION app_user_principal() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM principal_ensure(NEW.tenant_id, 'user:' || lower(NEW.email), 'user', 'local');
  RETURN NULL;
END $$;
CREATE TRIGGER app_user_principal AFTER INSERT OR UPDATE OF email ON app_user
  FOR EACH ROW EXECUTE FUNCTION app_user_principal();

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['principal', 'principal_alias', 'principal_membership', 'principal_closure',
    'identity_epoch']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
      USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
      WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)$p$, t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO as_app', t);
  END LOOP;
END $$;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO as_app;

-- Backfill / repair for one tenant: every account and flat membership becomes graph rows (idempotent), then
-- the closure is rebuilt from the edges. Returns the number of closure rows. Used here and by
-- `agentsearch acl-backfill`.
CREATE FUNCTION identity_backfill_tenant(t uuid) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
  r record;
  g bigint;
  m bigint;
BEGIN
  FOR r IN SELECT email FROM app_user WHERE tenant_id = t LOOP
    PERFORM principal_ensure(t, 'user:' || lower(r.email), 'user', 'local');
  END LOOP;
  FOR r IN SELECT group_name, user_email FROM group_membership WHERE tenant_id = t LOOP
    g := principal_ensure(t, 'group:' || r.group_name, 'group', 'local');
    m := principal_ensure(t, 'user:' || lower(r.user_email), 'user', 'local');
    IF g <> m THEN
      INSERT INTO principal_membership (tenant_id, group_id, member_id, source) VALUES (t, g, m, 'local')
      ON CONFLICT DO NOTHING;
    END IF;
  END LOOP;
  RETURN closure_rebuild(t);
END $$;

SELECT identity_backfill_tenant(id) FROM tenant;
