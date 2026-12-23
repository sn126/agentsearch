-- Access probes: pilot "leak probes" an admin declares and re-checks from the admin console.
-- Each row says "user U must (not) see document D"; a check evaluates D's acl_set against U's effective principal set
-- (the same rule every read uses, acl.visible_clause) and records the outcome. A row holds a document id and a user
-- email, so the erasure registry covers it (access/lifecycle.py): a document erasure deletes its probes, a user
-- erasure the user's probes.
CREATE TABLE access_probe (
  tenant_id uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  id uuid NOT NULL DEFAULT gen_random_uuid() PRIMARY KEY,
  user_email text NOT NULL,
  doc_id text NOT NULL,
  expect text NOT NULL CHECK (expect IN ('allow', 'deny')),
  note text,
  last_result text CHECK (last_result IN ('pass', 'fail', 'error')),
  last_visible boolean,
  last_checked_at timestamptz,
  created_by uuid,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, user_email, doc_id)
);
CREATE INDEX access_probe_doc ON access_probe (tenant_id, doc_id);

ALTER TABLE access_probe ENABLE ROW LEVEL SECURITY;
ALTER TABLE access_probe FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON access_probe
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
GRANT SELECT, INSERT, UPDATE, DELETE ON access_probe TO as_app;
