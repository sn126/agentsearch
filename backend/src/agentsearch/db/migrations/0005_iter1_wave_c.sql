-- OIDC single sign-on and audit actor snapshots.

-- ---------------------------------------------------------------- per-tenant OIDC config
-- Tenant-scoped and under RLS like every other tenant table: tenant admins use tenant_conn(), the unauthenticated
-- login flow resolves workspace -> tenant id from `tenant` (as_app may read it) and then uses tenant_conn(), and the
-- operator API uses system_conn(). client_secret_enc is a Fernet token (AS_SECRET_KEY) whose plaintext is bound to
-- the tenant id, so a ciphertext copied to another tenant's row does not decrypt there.
CREATE TABLE tenant_oidc (
  tenant_id uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  issuer text NOT NULL,
  client_id text NOT NULL,
  client_secret_enc text NULL,
  groups_claim text NOT NULL DEFAULT 'groups',
  allowed_domains text[] NOT NULL DEFAULT '{}',
  enabled boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE tenant_oidc ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_oidc FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenant_oidc
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
GRANT SELECT, INSERT, UPDATE, DELETE ON tenant_oidc TO as_app;

-- The IdP identity a user signed in with. Once bound, a later sign-in with the same email but a different
-- subject at the same issuer is refused (protects against email reassignment at the IdP).
ALTER TABLE app_user ADD COLUMN sso_issuer text NULL, ADD COLUMN sso_subject text NULL;

-- ---------------------------------------------------------------- sessions
-- SSO sessions are api_key rows with kind='session' and an expiry; API keys keep kind='key' and no expiry.
ALTER TABLE api_key
  ADD COLUMN kind text NOT NULL DEFAULT 'key' CHECK (kind IN ('key', 'session')),
  ADD COLUMN expires_at timestamptz NULL;
ALTER TABLE api_key ADD CONSTRAINT api_key_session_expires CHECK (kind = 'key' OR expires_at IS NOT NULL);
CREATE INDEX api_key_sessions_idx ON api_key (tenant_id, user_id, expires_at) WHERE kind = 'session';

-- ---------------------------------------------------------------- access log
ALTER TABLE access_log DROP CONSTRAINT access_log_action_check;
ALTER TABLE access_log ADD CONSTRAINT access_log_action_check
  CHECK (action IN ('search', 'extract', 'chat', 'research', 'run_read', 'monitor_match', 'sign_in'));

-- Snapshot of who the actor was at insert time, so rows stay readable after the user is deleted.
ALTER TABLE access_log ADD COLUMN actor_email text NULL, ADD COLUMN actor_label text NULL;

-- Filled at insert time for every writer (request path, workers, tests) unless the writer supplied them.
-- SECURITY INVOKER: runs as the inserting role, so RLS on app_user limits the lookup to the row's own tenant.
CREATE FUNCTION access_log_actor_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE u_email text; u_label text;
BEGIN
  IF NEW.actor_email IS NULL OR NEW.actor_label IS NULL THEN
    SELECT u.email, COALESCE(u.display_name, u.email) INTO u_email, u_label
      FROM app_user u WHERE u.id = NEW.actor_user_id AND u.tenant_id = NEW.tenant_id;
    NEW.actor_email := COALESCE(NEW.actor_email, u_email);
    NEW.actor_label := COALESCE(NEW.actor_label, u_label);
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER access_log_actor_snapshot BEFORE INSERT ON access_log
  FOR EACH ROW EXECUTE FUNCTION access_log_actor_snapshot();

-- Backfill existing rows from users that still exist.
UPDATE access_log a SET actor_email = u.email, actor_label = COALESCE(u.display_name, u.email)
  FROM app_user u
  WHERE u.id = a.actor_user_id AND u.tenant_id = a.tenant_id AND a.actor_email IS NULL;
