-- Server-side chat history, document viewer audit, onboarding.

-- Chat sessions: last activity, for the newest-first session list.
ALTER TABLE chat_session ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now();
UPDATE chat_session s SET updated_at = GREATEST(s.created_at, COALESCE(
  (SELECT max(COALESCE(r.finished_at, r.created_at)) FROM run r WHERE r.session_id = s.id), s.created_at));
CREATE INDEX chat_session_user_updated_idx ON chat_session (tenant_id, user_id, updated_at DESC, id DESC);

-- Reading a document through the in-app viewer has its own audit action.
ALTER TABLE access_log DROP CONSTRAINT access_log_action_check;
ALTER TABLE access_log ADD CONSTRAINT access_log_action_check
  CHECK (action IN ('search', 'extract', 'chat', 'research', 'run_read', 'monitor_match', 'sign_in',
                    'document_read'));

-- The setup checklist is dismissed per user, on the server, so it stays dismissed in every browser.
ALTER TABLE app_user ADD COLUMN onboarding_dismissed_at timestamptz NULL;
