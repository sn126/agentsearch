-- Roles beyond admin/member (route policy in agentsearch/authz.py) and browser cookie sessions.
--   auditor         read-only: audit log, chain verification, erasure receipts; no document content
--   security_admin  SSO, SCIM tokens, key management, audit; no member/connector administration
ALTER TABLE app_user DROP CONSTRAINT IF EXISTS app_user_role_check;
ALTER TABLE app_user ADD CONSTRAINT app_user_role_check
  CHECK (role IN ('admin', 'member', 'auditor', 'security_admin'));

-- A browser session made by signing in with an API key (or by exchanging a legacy localStorage key) points at that
-- key: revoking the key ends its sessions too (auth.principal_from_key checks the parent).
ALTER TABLE api_key ADD COLUMN parent_key_id uuid NULL REFERENCES api_key(id) ON DELETE CASCADE;
CREATE INDEX api_key_parent_idx ON api_key (parent_key_id) WHERE parent_key_id IS NOT NULL;
