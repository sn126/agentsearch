CREATE DATABASE agentsearch;
-- as_system: owner of the schema, used by migrations and background jobs. BYPASSRLS where the server allows it;
-- managed Postgres (RDS, Aurora, Cloud SQL, AlloyDB, Azure <= PG15) refuses it, and the role works without it
-- through the system_all policies (migration 0070, docs/security.md section 7). as_app is never a member of as_system.
CREATE ROLE as_system LOGIN PASSWORD 'as_system';
DO $$ BEGIN ALTER ROLE as_system BYPASSRLS;
EXCEPTION WHEN insufficient_privilege THEN
  RAISE NOTICE 'BYPASSRLS not allowed here (%): as_system relies on the system_all policies', SQLERRM;
END $$;
CREATE ROLE as_app LOGIN PASSWORD 'as_app';
\c agentsearch
ALTER DATABASE agentsearch OWNER TO as_system;
GRANT ALL ON SCHEMA public TO as_system;
ALTER SCHEMA public OWNER TO as_system;
-- Chunk index extensions. Both need a superuser; on managed Postgres the admin runs these.
-- pg_textsearch must be in shared_preload_libraries; without it the app uses tsvector/GIN instead.
CREATE EXTENSION IF NOT EXISTS vector;
DO $$ BEGIN CREATE EXTENSION IF NOT EXISTS pg_textsearch;
EXCEPTION WHEN OTHERS THEN RAISE NOTICE 'pg_textsearch not available (%): lexical search uses tsvector', SQLERRM;
END $$;
