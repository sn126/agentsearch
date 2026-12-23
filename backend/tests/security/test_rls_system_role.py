"""as_system without BYPASSRLS (managed Postgres: RDS, Aurora, Cloud SQL, AlloyDB, Azure <= PG15), migration 0070.

- coverage: every FORCE RLS table has the permissive system_all policy for as_system (also checked at startup);
  a table that misses it is detected, and as_ensure_system_policies() / as_tenant_table() fix it.
- as_app can neither become as_system nor read or write another tenant's rows.
- with as_system NOBYPASSRLS, the system role still sees, claims, updates and deletes every tenant's rows.
  The NOBYPASSRLS tests need AS_TEST_PG_SUPERUSER_URL (scripts/ci sets it) to flip the role attribute; the whole
  suite runs that way with `AS_CI_SYSTEM_NOBYPASSRLS=1 scripts/ci`.
docs/security.md section 7.
"""
import os
import uuid

import psycopg
import pytest
from psycopg import errors, sql

from agentsearch import db
from agentsearch.db import rls_check
from agentsearch.tasks import queue

pytestmark = pytest.mark.integration
SUPERUSER_URL = os.environ.get("AS_TEST_PG_SUPERUSER_URL")


async def force_tables() -> list[str]:
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            """SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND c.relforcerowsecurity
               ORDER BY 1""")).fetchall()
    return [r["relname"] for r in rows]


@pytest.fixture
async def nobypassrls():
    """as_system without BYPASSRLS for the duration of the test; the previous attribute is restored after."""
    if not SUPERUSER_URL:
        pytest.skip("AS_TEST_PG_SUPERUSER_URL not set (needed to ALTER ROLE as_system NOBYPASSRLS)")
    async with await psycopg.AsyncConnection.connect(SUPERUSER_URL, autocommit=True) as su:
        had = (await (await su.execute(
            "SELECT rolbypassrls FROM pg_roles WHERE rolname = 'as_system'")).fetchone())[0]
        await su.execute("ALTER ROLE as_system NOBYPASSRLS")
        await db.close_pools()  # fresh sessions (the attribute is read per query, but be explicit)
        try:
            yield su
        finally:
            if had:
                await su.execute("ALTER ROLE as_system BYPASSRLS")
            await db.close_pools()


# ---------------------------------------------------------------- (c) coverage


async def test_every_force_table_has_system_all_policy():
    tables = await force_tables()
    assert len(tables) >= 40, tables  # sanity: the tenant tables are forced
    assert await rls_check.missing_system_policies() == []
    await rls_check.check()  # the startup check passes


async def test_missing_policy_is_detected_and_repaired():
    t = f"rls_probe_{uuid.uuid4().hex[:8]}"
    ident = sql.Identifier(t)
    try:
        async with db.system_conn() as conn:
            await conn.execute(sql.SQL("CREATE TABLE {} (tenant_id uuid)").format(ident))
            await conn.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(ident))
            await conn.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(ident))
        assert t in await rls_check.missing_system_policies()
        with pytest.raises(rls_check.RlsInvariantError, match=t):
            await rls_check.check()
        async with db.system_conn() as conn:
            assert (await (await conn.execute("SELECT as_ensure_system_policies() AS n")).fetchone())["n"] == 1
        assert t not in await rls_check.missing_system_policies()
    finally:
        async with db.system_conn() as conn:
            await conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(ident))


async def test_as_tenant_table_creates_both_policies():
    t = f"rls_probe_{uuid.uuid4().hex[:8]}"
    ident = sql.Identifier(t)
    try:
        async with db.system_conn() as conn:
            await conn.execute(sql.SQL("CREATE TABLE {} (tenant_id uuid)").format(ident))
            await conn.execute("SELECT as_tenant_table(%s::regclass)", (t,))
            await conn.execute("SELECT as_tenant_table(%s::regclass)", (t,))  # idempotent
            rows = await (await conn.execute(
                "SELECT policyname, roles FROM pg_policies WHERE tablename = %s ORDER BY 1", (t,))).fetchall()
            forced = (await (await conn.execute(
                "SELECT relforcerowsecurity AS f FROM pg_class WHERE relname = %s", (t,))).fetchone())["f"]
        assert forced
        assert [(r["policyname"], r["roles"]) for r in rows] == [
            ("system_all", ["as_system"]), ("tenant_isolation", ["public"])]
        assert t not in await rls_check.missing_system_policies()
    finally:
        async with db.system_conn() as conn:
            await conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(ident))


# ---------------------------------------------------------------- (b) as_app stays confined


async def test_app_role_cannot_become_system_or_read_other_tenants(tenant_factory):
    a = await tenant_factory("a@rls-a.test")
    b = await tenant_factory("b@rls-b.test")
    assert await rls_check.app_role_problems() == []
    async with db.app_conn_no_tenant() as conn:
        with pytest.raises(errors.InsufficientPrivilege):
            await conn.execute("SET ROLE as_system")
    async with db.app_conn_no_tenant() as conn:
        with pytest.raises(errors.InsufficientPrivilege):
            await conn.execute("SET SESSION AUTHORIZATION as_system")

    tables = await force_tables()
    async with db.tenant_conn(a["tenant_id"]) as conn:
        for t in tables:
            n = (await (await conn.execute(
                sql.SQL("SELECT count(*) AS n FROM {} WHERE tenant_id = %s").format(sql.Identifier(t)),
                (b["tenant_id"],))).fetchone())["n"]
            assert n == 0, f"as_app in tenant A sees {n} rows of tenant B in {t}"
        assert (await (await conn.execute("SELECT count(*) AS n FROM app_user")).fetchone())["n"] == 1
    async with db.app_conn_no_tenant() as conn:  # no tenant context: nothing at all
        assert (await (await conn.execute("SELECT count(*) AS n FROM app_user")).fetchone())["n"] == 0
    async with db.tenant_conn(a["tenant_id"]) as conn:
        with pytest.raises(errors.InsufficientPrivilege):  # WITH CHECK: cannot write into tenant B
            await queue.enqueue(conn, "rls.probe", tenant_id=b["tenant_id"], queue=f"rls-{uuid.uuid4().hex}")


# ---------------------------------------------------------------- (a) as_system without BYPASSRLS


async def test_system_sees_every_row_without_bypassrls(nobypassrls, tenant_factory):
    a = await tenant_factory("a@rls-a.test")
    b = await tenant_factory("b@rls-b.test")
    async with db.system_conn() as conn:
        r = await (await conn.execute(
            "SELECT rolbypassrls AS b FROM pg_roles WHERE rolname = current_user")).fetchone()
        assert r["b"] is False
    su = nobypassrls
    for t in await force_tables():
        q = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(t))
        want = (await (await su.execute(q)).fetchone())[0]
        async with db.system_conn() as conn:
            got = (await (await conn.execute(q)).fetchone())["count"]
        assert got == want, f"as_system sees {got} of {want} rows in {t}"
    async with db.system_conn() as conn:
        users = (await (await conn.execute(
            "SELECT count(DISTINCT tenant_id) AS n FROM app_user WHERE tenant_id = ANY(%s)",
            ([a["tenant_id"], b["tenant_id"]],))).fetchone())["n"]
    assert users == 2
    await rls_check.check()


async def test_system_claims_and_finishes_tasks_of_all_tenants_without_bypassrls(nobypassrls, tenant_factory):
    a = await tenant_factory("a@rls-a.test")
    b = await tenant_factory("b@rls-b.test")
    q = f"rls-{uuid.uuid4().hex[:10]}"
    async with db.tenant_conn(a["tenant_id"]) as conn:  # tenant-side enqueue (as_app)
        await queue.enqueue(conn, "rls.probe", tenant_id=a["tenant_id"], queue=q)
    async with db.system_conn() as conn:  # system-side enqueue for another tenant (no tenant context)
        await queue.enqueue(conn, "rls.probe", tenant_id=b["tenant_id"], queue=q)
    claimed = await queue.claim(q, 10, "rls-test-worker", 30)
    assert {str(t["tenant_id"]) for t in claimed} == {str(a["tenant_id"]), str(b["tenant_id"])}
    for t in claimed:
        assert await queue.finish(str(t["id"]), t["attempts"], "completed", result={"ok": True})
    async with db.system_conn() as conn:
        rows = await (await conn.execute("SELECT state FROM task WHERE queue = %s", (q,))).fetchall()
        assert [r["state"] for r in rows] == ["completed", "completed"]
        assert (await conn.execute("DELETE FROM task WHERE queue = %s", (q,))).rowcount == 2
