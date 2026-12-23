#!/bin/bash
# Production database bootstrap (runs once, on an empty data directory, from docker-entrypoint-initdb.d).
# Role passwords come from the environment; there are no defaults. Dev uses deploy/postgres-init.sql instead.
set -euo pipefail
: "${AS_PG_SYSTEM_PASSWORD:?AS_PG_SYSTEM_PASSWORD is required}"
: "${AS_PG_APP_PASSWORD:?AS_PG_APP_PASSWORD is required}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v sys_pw="$AS_PG_SYSTEM_PASSWORD" -v app_pw="$AS_PG_APP_PASSWORD" <<'SQL'
CREATE DATABASE agentsearch;
-- as_system: owner of the schema, used by migrations and background jobs. BYPASSRLS where the server allows it;
-- managed Postgres (RDS, Aurora, Cloud SQL, AlloyDB, Azure <= PG15) refuses it, and the role works without it
-- through the system_all policies (migration 0070, docs/security.md section 7). as_app is never a member of as_system.
CREATE ROLE as_system LOGIN PASSWORD :'sys_pw';
DO $$ BEGIN ALTER ROLE as_system BYPASSRLS;
EXCEPTION WHEN insufficient_privilege THEN
  RAISE NOTICE 'BYPASSRLS not allowed here (%): as_system relies on the system_all policies', SQLERRM;
END $$;
CREATE ROLE as_app LOGIN PASSWORD :'app_pw';
\c agentsearch
ALTER DATABASE agentsearch OWNER TO as_system;
GRANT ALL ON SCHEMA public TO as_system;
ALTER SCHEMA public OWNER TO as_system;
-- chunk index extensions (deploy/postgres/Dockerfile); pg_textsearch needs shared_preload_libraries (compose sets it)
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_textsearch;
SQL
