-- Tenancy admin, self sign-up.
-- RLS facts: tenant and api_key have NO row-level security (as_app had SELECT only); app_user and
-- group_membership have RLS. Tenant-admin code must therefore filter api_key by tenant_id explicitly.

ALTER TABLE tenant
  ADD COLUMN monthly_budget_usd numeric(12, 6) NULL,
  ADD COLUMN status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended'));

ALTER TABLE app_user
  ADD COLUMN role text NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member'));

UPDATE app_user u SET role = 'admin'
WHERE u.id = (SELECT id FROM app_user x WHERE x.tenant_id = u.tenant_id ORDER BY x.created_at, x.id LIMIT 1);

ALTER TABLE api_key
  ADD COLUMN id uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
  ADD COLUMN label text,
  ADD COLUMN prefix text,
  ADD COLUMN last_used_at timestamptz,
  ADD COLUMN revoked_at timestamptz;
CREATE INDEX api_key_user_idx ON api_key (tenant_id, user_id);

CREATE TABLE invite (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code_hash text NOT NULL UNIQUE,
  prefix text,
  note text,
  budget_usd numeric(12, 6) NULL,
  max_uses int NOT NULL DEFAULT 1,
  uses int NOT NULL DEFAULT 0,
  expires_at timestamptz NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz NULL
);
-- invite: as_system only (no grant to as_app).

-- Tenant admins manage keys through the app role; api_key has no RLS, so queries filter tenant_id.
GRANT INSERT, UPDATE, DELETE ON api_key TO as_app;
