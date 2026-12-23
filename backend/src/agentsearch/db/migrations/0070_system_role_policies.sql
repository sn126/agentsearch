-- Managed Postgres (RDS, Aurora, Cloud SQL, AlloyDB, Azure Flexible <= PG15) will not grant BYPASSRLS to a role,
-- so as_system must not depend on it. Every FORCE ROW LEVEL SECURITY table gets, next to its tenant_isolation
-- policy, a permissive `system_all` policy for as_system only. Policies are OR-ed: as_app (never a member of
-- as_system) still sees only its tenant; as_system sees every row with or without BYPASSRLS. docs/security.md
-- "Database roles and row-level security".
--
-- Convention for new tenant tables (any migration after this one): call
--     SELECT as_tenant_table('my_table');
-- which enables + forces RLS and creates both tenant_isolation and system_all. The migration runner also calls
-- as_ensure_system_policies() after every run (so tables created by migrations numbered below 0070 but merged
-- later are covered), and the API, worker and projector refuse to start if any FORCE table lacks system_all
-- (db/rls_check.py).

CREATE OR REPLACE FUNCTION as_ensure_system_policies() RETURNS integer LANGUAGE plpgsql
SET search_path = public AS $$
DECLARE
  t regclass;
  n integer := 0;
BEGIN
  FOR t IN
    SELECT c.oid::regclass FROM pg_class c JOIN pg_namespace ns ON ns.oid = c.relnamespace
    WHERE ns.nspname = 'public' AND c.relkind IN ('r', 'p') AND c.relforcerowsecurity
      AND NOT EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid AND p.polname = 'system_all')
    ORDER BY c.relname
  LOOP
    EXECUTE format('CREATE POLICY system_all ON %s AS PERMISSIVE FOR ALL TO as_system USING (true) WITH CHECK (true)', t);
    n := n + 1;
  END LOOP;
  RETURN n;
END $$;

CREATE OR REPLACE FUNCTION as_tenant_table(t regclass) RETURNS void LANGUAGE plpgsql
SET search_path = public AS $$
BEGIN
  EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', t);
  EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY', t);
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = t AND polname = 'tenant_isolation') THEN
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %s
      USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
      WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)$p$, t);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = t AND polname = 'system_all') THEN
    EXECUTE format('CREATE POLICY system_all ON %s AS PERMISSIVE FOR ALL TO as_system USING (true) WITH CHECK (true)', t);
  END IF;
END $$;

REVOKE ALL ON FUNCTION as_ensure_system_policies() FROM PUBLIC;
REVOKE ALL ON FUNCTION as_tenant_table(regclass) FROM PUBLIC;

SELECT as_ensure_system_policies();
