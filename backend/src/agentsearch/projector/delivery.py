"""Webhook delivery for monitor events: exponential backoff, max 5 attempts."""
import logging
from datetime import UTC, datetime
from uuid import UUID

import httpx

from agentsearch import db

log = logging.getLogger("agentsearch.projector.delivery")

MAX_ATTEMPTS = 5
BACKOFF_BASE_S = 2.0  # wait BASE * 2**(attempts-1) after attempt number `attempts`


async def deliver_once(tenant_id: UUID | str | None = None, limit: int = 50,
                       client: httpx.AsyncClient | None = None) -> int:
    """Try every due undelivered event once. Returns the number of attempts made."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=10)
    n = 0
    try:
        async with db.system_conn() as conn:
            rows = await (await conn.execute(
                """SELECT e.id, e.monitor_id, e.doc_id, e.doc_version, e.created_at, e.attempts,
                          m.webhook_url, d.title
                   FROM monitor_event e
                   JOIN monitor m ON m.tenant_id = e.tenant_id AND m.id = e.monitor_id
                   LEFT JOIN document d ON d.tenant_id = e.tenant_id AND d.id = e.doc_id
                   WHERE e.delivered_at IS NULL AND e.attempts < %s AND m.active
                     AND m.webhook_url IS NOT NULL
                     AND (e.last_attempt_at IS NULL
                          OR e.last_attempt_at + (%s * power(2, e.attempts - 1)) * interval '1 second' <= now())
                     AND (%s::uuid IS NULL OR e.tenant_id = %s::uuid)
                   ORDER BY e.created_at LIMIT %s FOR UPDATE OF e SKIP LOCKED""",
                (MAX_ATTEMPTS, BACKOFF_BASE_S, tenant_id and str(tenant_id), tenant_id and str(tenant_id),
                 limit),
            )).fetchall()
            for r in rows:
                payload = {"monitor_id": str(r["monitor_id"]), "doc_id": r["doc_id"],
                           "doc_version": r["doc_version"], "title": r["title"] or "",
                           "created_at": r["created_at"].astimezone(UTC).isoformat()}
                err = None
                try:
                    resp = await client.post(r["webhook_url"], json=payload)
                    if resp.status_code >= 300:
                        err = f"HTTP {resp.status_code}"
                except Exception as e:
                    err = f"{type(e).__name__}: {e}"[:500]
                n += 1
                now = datetime.now(UTC)
                if err is None:
                    await conn.execute(
                        "UPDATE monitor_event SET attempts = attempts + 1, last_attempt_at = %s, "
                        "delivered_at = %s, last_error = NULL WHERE id = %s", (now, now, r["id"]))
                else:
                    log.warning("webhook delivery failed for event %s: %s", r["id"], err)
                    await conn.execute(
                        "UPDATE monitor_event SET attempts = attempts + 1, last_attempt_at = %s, "
                        "last_error = %s WHERE id = %s", (now, err, r["id"]))
    finally:
        if own:
            await client.aclose()
    return n
