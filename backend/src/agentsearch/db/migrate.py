"""Apply SQL migrations in order (plain SQL runner)."""
import asyncio
from pathlib import Path

import psycopg

from agentsearch.config import settings
from agentsearch.db import tls_kwargs

MIGRATIONS = Path(__file__).parent / "migrations"


async def migrate() -> list[str]:
    applied: list[str] = []
    url = settings().system_database_url
    async with await psycopg.AsyncConnection.connect(
            url, autocommit=True, **tls_kwargs(url)) as conn:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz DEFAULT now())"
        )
        done = {r[0] for r in await (await conn.execute("SELECT name FROM schema_migrations")).fetchall()}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            async with conn.transaction():
                await conn.execute(f.read_text())
                await conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (f.name,))
            applied.append(f.name)
        # Every FORCE RLS table needs the as_system policy (0070): covers tables from migrations that sort before
        # 0070 but were merged after it ran. Idempotent; a no-op when nothing is missing.
        if (await (await conn.execute(
                "SELECT to_regprocedure('as_ensure_system_policies()') IS NOT NULL")).fetchone())[0]:
            await conn.execute("SELECT as_ensure_system_policies()")
    return applied


if __name__ == "__main__":
    print(asyncio.run(migrate()))
