-- SCIM 2.0 provisioning tokens (ee pack). One bearer token per IdP connection; only the SHA-256 of
-- the token is stored. Looked up by hash before the tenant is known, so like api_key this table has no RLS and
-- every tenant-admin query filters tenant_id explicitly.
-- `source` names the IdP (entra, okta, generic): it namespaces externalId aliases and group keys
-- (group:entra:<object id> matches what the Entra directory pull and SharePoint ACLs use).
CREATE TABLE scim_token (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  token_hash text NOT NULL UNIQUE,
  prefix text NOT NULL,
  source text NOT NULL CHECK (source IN ('entra', 'okta', 'generic')),
  label text,
  created_at timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz,
  revoked_at timestamptz
);
CREATE INDEX scim_token_tenant ON scim_token (tenant_id);
GRANT SELECT, INSERT, UPDATE ON scim_token TO as_app;
