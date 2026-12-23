"""Connection pools with tenant context (RLS).

tenant_conn(tid): app role, one transaction, app.tenant_id set for the transaction only.
system_conn(): as_system, sees every tenant via the system_all policies (BYPASSRLS not required, migration
0070); for migrations, projector, workers, bootstrap.
"""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from agentsearch.config import settings

_app_pool: AsyncConnectionPool | None = None


def tls_kwargs(url: str) -> dict[str, str]:
    """libpq TLS settings from AS_PG_SSL* (docs/security.md "TLS"); parameters already in the URL win."""
    return {k: v for k, v in settings().pg_kwargs().items() if f"{k}=" not in url}
_sys_pool: AsyncConnectionPool | None = None


async def _pool(system: bool) -> AsyncConnectionPool:
    global _app_pool, _sys_pool
    if system:
        if _sys_pool is None:
            _sys_pool = AsyncConnectionPool(
                settings().system_database_url, min_size=1, max_size=10, open=False,
                kwargs={"row_factory": dict_row, **tls_kwargs(settings().system_database_url)},
            )
            await _sys_pool.open()
        return _sys_pool
    if _app_pool is None:
        _app_pool = AsyncConnectionPool(
            settings().database_url, min_size=1, max_size=20, open=False,
            kwargs={"row_factory": dict_row, **tls_kwargs(settings().database_url)}
        )
        await _app_pool.open()
    return _app_pool


@asynccontextmanager
async def tenant_conn(tenant_id: UUID | str) -> AsyncIterator[AsyncConnection]:
    pool = await _pool(system=False)
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
            yield conn


@asynccontextmanager
async def app_conn_no_tenant() -> AsyncIterator[AsyncConnection]:
    """App role without tenant context: sees only global tables (tenant, api_key)."""
    pool = await _pool(system=False)
    async with pool.connection() as conn:
        async with conn.transaction():
            yield conn


@asynccontextmanager
async def system_conn() -> AsyncIterator[AsyncConnection]:
    pool = await _pool(system=True)
    async with pool.connection() as conn:
        async with conn.transaction():
            yield conn


async def close_pools() -> None:
    global _app_pool, _sys_pool
    for p in (_app_pool, _sys_pool):
        if p is not None:
            await p.close()
    _app_pool = _sys_pool = None
