"""Run event log. Valkey stream per run, flushed to Postgres run_event.

Event ids are "<seq>-0" with seq = 1, 2, ... so SSE ids map 1:1 to stream ids. Each entry carries its emit time
(`ts`, epoch milliseconds, UTC) so run_event.ts is when the event happened, not when the log was flushed; entries
written before that field existed fall back to the flush time.
"""
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import redis.asyncio as redis
from redis.exceptions import TimeoutError as RedisTimeout

from agentsearch import db
from agentsearch.config import settings
from agentsearch.types import RunEvent

TTL_S = 24 * 3600
TERMINAL_TYPES = ("final", "error")
_client: redis.Redis | None = None


def client() -> redis.Redis:
    global _client
    if _client is None:
        # Blocking XREAD waits up to block_ms; the socket must not time out first (redis-py default socket_timeout).
        tls = {"ssl_ca_certs": str(settings().valkey_ca_file)} if settings().valkey_ca_file else {}
        _client = redis.from_url(settings().valkey_url, decode_responses=True, socket_timeout=None,
                                 socket_keepalive=True, health_check_interval=30, **tls)
    return _client


def _key(run_id: UUID | str) -> str:
    return f"run:{run_id}"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


async def append(run_id: UUID | str, type_: str, data: dict[str, Any]) -> int:
    c = client()
    ts = now_ms()
    seq = await c.incr(f"{_key(run_id)}:seq")
    await c.xadd(_key(run_id), {"type": type_, "data": json.dumps(data, default=str), "ts": str(ts)}, id=f"{seq}-0")
    await c.expire(_key(run_id), TTL_S)
    await c.expire(f"{_key(run_id)}:seq", TTL_S)
    return seq


def _ts(ms: str | int | None) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, UTC) if ms not in (None, "") else None
    except (TypeError, ValueError, OverflowError):
        return None


def _parse(entry_id: str, fields: dict[str, str]) -> RunEvent:
    return RunEvent(seq=int(entry_id.split("-")[0]), type=fields["type"], data=json.loads(fields["data"]),
                    ts=_ts(fields.get("ts")))


async def read(tenant_id: UUID, run_id: UUID | str, after_seq: int = 0) -> list[RunEvent]:
    entries = await client().xrange(_key(run_id), min=f"({after_seq}-0" if after_seq else "-", max="+")
    if entries:
        return [_parse(i, f) for i, f in entries]
    async with db.tenant_conn(tenant_id) as conn:
        rows = await (
            await conn.execute(
                "SELECT seq, type, data, ts FROM run_event WHERE run_id = %s AND seq > %s ORDER BY seq",
                (str(run_id), after_seq),
            )
        ).fetchall()
    return [RunEvent(seq=r["seq"], type=r["type"], data=r["data"], ts=r["ts"]) for r in rows]


async def follow(
    tenant_id: UUID, run_id: UUID | str, after_seq: int = 0, block_ms: int = 15000,
    stop_check: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[RunEvent | None]:
    """Yield events after after_seq, then block for new ones. Yields None on idle timeout (keepalive).
    Stops after a 'final' or 'error' event, or when `stop_check()` (asked on each idle timeout) returns True:
    a run that ended without a terminal event (workflow killed) must not be followed forever."""
    last = after_seq
    for ev in await read(tenant_id, run_id, after_seq):
        last = ev.seq
        yield ev
        if ev.type in ("final", "error"):
            return
    while True:
        try:
            res = await client().xread({_key(run_id): f"{last}-0"}, block=block_ms, count=100)
        except RedisTimeout:
            res = None  # treat a socket timeout like an idle block: keepalive, check the run, try again
        if not res:
            if stop_check is not None and await stop_check():
                return
            yield None
            continue
        for _stream, entries in res:
            for i, f in entries:
                ev = _parse(i, f)
                last = ev.seq
                yield ev
                if ev.type in ("final", "error"):
                    return


async def flush_to_pg(tenant_id: UUID, run_id: UUID | str) -> int:
    events = [e for e in await read(tenant_id, run_id, 0)]
    async with db.tenant_conn(tenant_id) as conn, conn.cursor() as cur:
        await cur.executemany(
            """INSERT INTO run_event (tenant_id, run_id, seq, type, data, ts)
                   VALUES (%s, %s, %s, %s, %s, COALESCE(%s, now())) ON CONFLICT DO NOTHING""",
            [(str(tenant_id), str(run_id), e.seq, e.type, json.dumps(e.data, default=str), e.ts)
             for e in events],
        )
    return len(events)


def terminal_event(status: str, output: Any = None, basis: Any = None, cost_usd: float = 0.0,
                   error: Any = None, timing: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """The last event of a run, as agent_finalize writes it: `final` (completed/cancelled) or `error`.
    `timing` (optional): {llm_calls: [...], finalize_ms}, the inputs of the run's timing breakdown (timing.py)."""
    from agentsearch.runerrors import error_obj
    data = {"status": status, "output": output, "basis": basis, "cost_usd": cost_usd, "error": error_obj(error)}
    if timing:
        data["timing"] = timing
    return ("final" if status in ("completed", "cancelled") else "error", data)


async def append_terminal(tenant_id: UUID | str, run_id: UUID | str, type_: str, data: dict[str, Any]) -> bool:
    """Append a terminal event unless the run already has one, and persist it to Postgres. Works after the
    Valkey stream expired (the event then goes straight to run_event after the stored ones). -> appended?"""
    evs = await read(UUID(str(tenant_id)), run_id, 0)
    if evs and evs[-1].type in TERMINAL_TYPES:
        return False
    if not evs or await client().exists(_key(run_id)):  # live stream, or no events anywhere: use Valkey
        if not evs:
            await client().delete(f"{_key(run_id)}:seq")  # start numbering at 1
        await append(run_id, type_, data)
        await flush_to_pg(UUID(str(tenant_id)), run_id)
        return True
    async with db.tenant_conn(tenant_id) as conn:  # stream expired: events live only in Postgres
        await conn.execute(
            """INSERT INTO run_event (tenant_id, run_id, seq, type, data, ts) VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT DO NOTHING""",
            (str(tenant_id), str(run_id), evs[-1].seq + 1, type_, json.dumps(data, default=str),
             datetime.now(UTC)))
    return True
