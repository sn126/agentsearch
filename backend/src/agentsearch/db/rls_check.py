"""Row-level security invariants, checked at startup (API, worker, projector) and in CI.

1. Every table with FORCE ROW LEVEL SECURITY has a permissive `system_all` policy FOR ALL TO as_system with
   USING (true) WITH CHECK (true). Without it, as_system on managed Postgres (no BYPASSRLS) would silently see
   only rows matching the tenant policy, i.e. none, and background jobs would do nothing.
2. The app role is not as_system, has no BYPASSRLS, and is not a member of as_system (it could SET ROLE).

docs/security.md "Database roles and row-level security".
"""
import logging

from agentsearch import db

log = logging.getLogger(__name__)

SYSTEM_ROLE = "as_system"

MISSING_SQL = """
SELECT c.relname
FROM pg_class c JOIN pg_namespace ns ON ns.oid = c.relnamespace
WHERE ns.nspname = 'public' AND c.relkind IN ('r', 'p') AND c.relforcerowsecurity
  AND NOT EXISTS (
    SELECT 1 FROM pg_policies p
    WHERE p.schemaname = ns.nspname AND p.tablename = c.relname AND p.permissive = 'PERMISSIVE'
      AND p.cmd = 'ALL' AND %(role)s = ANY (p.roles) AND p.qual = 'true' AND p.with_check = 'true')
ORDER BY 1
"""


class RlsInvariantError(RuntimeError):
    pass


async def missing_system_policies() -> list[str]:
    async with db.system_conn() as conn:
        rows = await (await conn.execute(MISSING_SQL, {"role": SYSTEM_ROLE})).fetchall()
    return [r["relname"] for r in rows]


async def app_role_problems() -> list[str]:
    async with db.app_conn_no_tenant() as conn:
        r = await (await conn.execute(
            """SELECT current_user AS role, r.rolbypassrls AS bypass, r.rolsuper AS super,
                      pg_has_role(current_user, %(sys)s, 'MEMBER') AS member
               FROM pg_roles r WHERE r.rolname = current_user""", {"sys": SYSTEM_ROLE})).fetchone()
    problems = []
    if r["role"] == SYSTEM_ROLE or r["member"]:
        problems.append(f"app role {r['role']} is (a member of) {SYSTEM_ROLE}")
    if r["bypass"] or r["super"]:
        problems.append(f"app role {r['role']} has BYPASSRLS or SUPERUSER")
    return problems


async def system_bypasses_rls() -> bool:
    async with db.system_conn() as conn:
        r = await (await conn.execute(
            "SELECT rolbypassrls OR rolsuper AS b FROM pg_roles WHERE rolname = current_user")).fetchone()
    return bool(r["b"])


async def check() -> None:
    """Raise RlsInvariantError if an invariant is broken; log the BYPASSRLS mode once."""
    problems = []
    missing = await missing_system_policies()
    if missing:
        problems.append(f"FORCE RLS tables without a system_all policy for {SYSTEM_ROLE}: {', '.join(missing)} "
                        "(run `agentsearch migrate`; new tenant tables must use as_tenant_table())")
    problems += await app_role_problems()
    if problems:
        raise RlsInvariantError("row-level security invariants broken: " + "; ".join(problems))
    log.info("RLS check ok (%s %s BYPASSRLS; system_all policies present)", SYSTEM_ROLE,
             "has" if await system_bypasses_rls() else "runs without")
