"""Raw search for a string in every store, independent of the registry (the erasure gate's second, blind check):
every row of every table in the database (`row::text`, system role, RLS bypassed), every Valkey key and value,
every OpenSearch index, and every object-store path and content. Returns {location: hits} for the places that
still hold it. Meant for unique canary strings in tests and for an operator's spot checks (`agentsearch lifecycle
scan`); it reads everything, so it is slow on a large deployment.
"""
import asyncio
import json
from typing import Any

from agentsearch import db, objstore, runlog


async def scan_postgres(needle: str) -> dict[str, int]:
    out: dict[str, int] = {}
    async with db.system_conn() as conn:
        tables = [r["t"] for r in await (await conn.execute(
            "SELECT quote_ident(table_name) AS t FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1")).fetchall()]
        for t in tables:
            r = await (await conn.execute(f"SELECT count(*) AS n FROM {t} x WHERE strpos(x::text, %s) > 0",
                                          (needle,))).fetchone()
            if r["n"]:
                out[f"postgres:{t}"] = int(r["n"])
    return out


async def scan_valkey(needle: str) -> dict[str, int]:
    c = runlog.client()
    out: dict[str, int] = {}
    async for k in c.scan_iter(count=1000):
        t = await c.type(k)
        if t == "stream":
            val: Any = await c.xrange(k)
        elif t == "string":
            val = await c.get(k)
        elif t == "hash":
            val = await c.hgetall(k)
        elif t == "list":
            val = await c.lrange(k, 0, -1)
        elif t == "set":
            val = sorted(await c.smembers(k))
        elif t == "zset":
            val = await c.zrange(k, 0, -1)
        else:
            val = None
        if needle in k or needle in json.dumps(val, default=str):
            out[f"valkey:{k}"] = 1
    return out


async def scan_opensearch(needle: str) -> dict[str, int]:
    from agentsearch import index
    if "opensearch" not in index.configured():
        return {}
    from agentsearch.index.mappings import os_client
    q = {"query": {"query_string": {"query": f"*{needle}*", "fields": ["*"], "analyze_wildcard": True,
                                    "allow_leading_wildcard": True, "lenient": True}}}
    r = await os_client().search(index="*,-.*", body=q, size=0, track_total_hits=True, ignore_unavailable=True)
    n = int(r["hits"]["total"]["value"])
    # also an exact token match (an analysed text field may not answer the wildcard form)
    r2 = await os_client().search(index="*,-.*", body={"query": {"multi_match": {"query": needle, "fields": ["*"],
                                                                                    "lenient": True}}},
                                  size=0, track_total_hits=True, ignore_unavailable=True)
    n = max(n, int(r2["hits"]["total"]["value"]))
    return {"opensearch": n} if n else {}


def scan_objects(needle: str) -> dict[str, int]:
    out: dict[str, int] = {}
    b = needle.encode()
    for k in objstore.list_keys():
        try:
            hit = needle in k or b in objstore.get_bytes(k)
        except FileNotFoundError:
            continue
        if hit:
            out[f"objects:{k}"] = 1
    return out


async def scan(needle: str) -> dict[str, int]:
    """Every location that still holds `needle` (empty: nowhere)."""
    if len(needle) < 8:
        raise ValueError("scan needs a needle of at least 8 characters")
    out: dict[str, int] = {}
    out.update(await scan_postgres(needle))
    out.update(await scan_valkey(needle))
    out.update(await scan_opensearch(needle))
    out.update(await asyncio.to_thread(scan_objects, needle))
    return out
