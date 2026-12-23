-- One-time setup of a managed or customer-run Postgres >= 17 for agentsearch (docs/security.md §7, docs/install.md
-- §2.3), run by the provider's admin role (rds_superuser, cloudsqlsuperuser, azure_pg_admin) connected to the
-- `postgres` database, with psql variables for the passwords:
--   psql "host=... user=<admin> dbname=postgres sslmode=verify-full" -v sys_pw=... -v app_pw=... -f managed-postgres-setup.sql
-- The Helm chart never creates roles on an external database. as_system needs no BYPASSRLS (the system_all policies
-- of migration 0070 cover it). Never GRANT as_system TO as_app or to any role the application uses.
CREATE ROLE as_system LOGIN PASSWORD :'sys_pw';
CREATE ROLE as_app LOGIN PASSWORD :'app_pw';
GRANT as_system TO CURRENT_USER;
CREATE DATABASE agentsearch OWNER as_system;
\c agentsearch
ALTER SCHEMA public OWNER TO as_system;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
-- optional, where offered (Cloud SQL, AlloyDB): CREATE EXTENSION IF NOT EXISTS pg_textsearch;
-- optional afterwards (keep it if this admin restores backups): REVOKE as_system FROM CURRENT_USER;
