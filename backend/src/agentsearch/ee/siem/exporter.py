"""Cursor-driven export: read rows after the cursor, deliver, advance only on success (at-least-once)."""
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from agentsearch import db

from . import format as fmt
from .config import Sink, siem_settings
from .transport import ConnectFactory, DeliveryError, send_sentinel, send_syslog, send_webhook

log = logging.getLogger("agentsearch.siem")

ROW_COLS = ("tenant_id, seq, at, action, actor_user_id, actor_kind, actor_email, actor_label, key_id, query, "
            "doc_ids, denied_count, run_id, request_id, target_type, target_id, details, redacted_at, "
            "payload_hash, prev_hash, entry_hash")


async def _cursor(conn, sink: str, tenant_id) -> int:
    row = await (await conn.execute("SELECT last_seq FROM siem_cursor WHERE sink = %s AND tenant_id = %s",
                                    (sink, tenant_id))).fetchone()
    return row["last_seq"] if row else 0


async def _advance(conn, sink: str, tenant_id, last: int) -> None:
    await conn.execute(
        "INSERT INTO siem_cursor (sink, tenant_id, last_seq) VALUES (%s, %s, %s) "
        "ON CONFLICT (sink, tenant_id) DO UPDATE SET last_seq = EXCLUDED.last_seq, last_error = NULL, "
        "updated_at = now()", (sink, tenant_id, last))


async def _fail(sink: str, tenant_id, err: str) -> None:
    async with db.system_conn() as conn:
        await conn.execute(
            "INSERT INTO siem_cursor (sink, tenant_id, last_error) VALUES (%s, %s, %s) "
            "ON CONFLICT (sink, tenant_id) DO UPDATE SET last_error = EXCLUDED.last_error, updated_at = now()",
            (sink, tenant_id, err[:200]))


async def _deliver(sink: Sink, events: list[dict[str, Any]], timeout_s: float,
                   http_transport: httpx.AsyncBaseTransport | None, connect: ConnectFactory | None) -> None:
    if sink.kind == "webhook":
        await send_webhook(sink, fmt.json_batch(events, sink.name), timeout_s=timeout_s, transport=http_transport)
    elif sink.kind == "sentinel":
        bodies = fmt.split_by_size([fmt.sentinel_record(e) for e in events])
        await send_sentinel(sink, bodies, timeout_s=timeout_s, transport=http_transport)
    else:
        frames = [fmt.octet_frame(fmt.syslog_message(e, sink.format)) for e in events]
        await send_syslog(sink, frames, timeout_s=timeout_s, connect=connect)


async def _export_tenant(sink: Sink, tenant_id, batch: int, timeout_s: float, http_transport, connect) -> dict:
    out = {"tenant_id": str(tenant_id), "events": 0, "error": None}
    anchor_sink = f"{sink.name}#anchor"
    while True:
        async with db.system_conn() as conn:
            last = await _cursor(conn, sink.name, tenant_id)
            last_anchor = await _cursor(conn, anchor_sink, tenant_id)
            rows = await (await conn.execute(
                f"SELECT {ROW_COLS} FROM access_log WHERE tenant_id = %s AND seq > %s ORDER BY seq LIMIT %s",
                (tenant_id, last, batch))).fetchall()
            anchors = await (await conn.execute(
                "SELECT id, tenant_id, seq, entry_hash, at FROM audit_anchor WHERE tenant_id = %s AND id > %s "
                "ORDER BY id LIMIT %s", (tenant_id, last_anchor, batch))).fetchall()
        if not rows and not anchors:
            return out
        events = [fmt.event_from_row(r) for r in rows] + [fmt.event_from_anchor(a) for a in anchors]
        try:
            await _deliver(sink, events, timeout_s, http_transport, connect)
        except DeliveryError as e:
            out["error"] = str(e)
            await _fail(sink.name, tenant_id, str(e))
            log.warning("siem sink %s tenant %s: %s", sink.name, tenant_id, e)
            return out
        async with db.system_conn() as conn:
            if rows:
                await _advance(conn, sink.name, tenant_id, rows[-1]["seq"])
            if anchors:
                await _advance(conn, anchor_sink, tenant_id, anchors[-1]["id"])
        out["events"] += len(events)
        if len(rows) < batch and len(anchors) < batch:
            return out


async def export_sink(sink: Sink, *, batch_size: int | None = None, tenant_ids: list[Any] | None = None,
                      timeout_s: float | None = None, http_transport: httpx.AsyncBaseTransport | None = None,
                      connect: ConnectFactory | None = None) -> dict:
    """Export every tenant's new audit rows (and anchors) to one sink. Returns {sink, started_at, events, errors,
    tenants: [{tenant_id, events, error}]}. `tenant_ids` restricts the run (tests)."""
    cfg = siem_settings()
    batch = batch_size or cfg.batch_size
    timeout = timeout_s or cfg.timeout_s
    if tenant_ids is None:
        async with db.system_conn() as conn:
            tids = [r["id"] for r in await (await conn.execute("SELECT id FROM tenant ORDER BY id")).fetchall()]
    else:
        tids = list(tenant_ids)
    res = [await _export_tenant(sink, t, batch, timeout, http_transport, connect) for t in tids]
    res = [r for r in res if r["events"] or r["error"]]
    return {"sink": sink.name, "started_at": datetime.now(UTC).isoformat(), "events": sum(r["events"] for r in res),
            "errors": sum(1 for r in res if r["error"]), "tenants": res}


async def export_all(**kw) -> list[dict]:
    return [await export_sink(s, **kw) for s in siem_settings().sinks]
