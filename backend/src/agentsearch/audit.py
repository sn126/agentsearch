"""Audit log: access events (who read which documents) and admin/config events,
one per-tenant hash-chained stream in access_log (migration 0051; verifier in audit_chain.py).

API for every lane:
- `log_access(p, action, ...)`: access events, fire-and-forget from request handlers.
- `await record(conn, tenant_id, action, actor=p | actor_kind="operator"|"scim"|"system", target_type=..., target_id=...,
  details={...})`: admin events, inserted on the caller's transaction so the event commits (or rolls back) with
  the change it describes. Use this for anything that changes configuration, identity, keys or data lifecycle.
- `log_event(...)`: the same event, fire-and-forget, when there is no transaction to join.
- Redaction (erasure) is an UPDATE of payload columns by the system role; the chain survives it (see 0051).
Actions must be registered in ACTIONS (the database only checks the name's shape).

Rows are appended on a background task so a request never waits for, or fails because of, the audit insert. A
failed insert is retried once; if it still fails the whole row is logged at ERROR (`audit_write_failed {json}`) so it
can be replayed from the logs, and the request is unaffected. `as_app` can only INSERT and SELECT the table.
"""
import asyncio
import json
import logging
import re
from collections.abc import Iterable
from contextvars import ContextVar
from typing import Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from agentsearch import db
from agentsearch.types import Principal

log = logging.getLogger(__name__)

ACCESS_ACTIONS = ("search", "extract", "chat", "research", "run_read", "monitor_match", "sign_in",
                  "document_read", "connector_connected", "connector_reauth", "connector_disconnected")
ADMIN_ACTIONS = (
    # sign-in and sessions
    "sign_out", "session_revoked", "sign_in_failed",
    # members, roles, service accounts
    "user_added", "user_removed", "role_changed", "groups_changed",
    "service_account_created", "service_account_updated", "service_account_deleted",
    # API keys
    "key_created", "key_revoked",
    # connectors
    "connector_created", "connector_updated", "connector_deleted", "connector_sync_started",
    # SSO / SCIM / model configuration
    "sso_config_changed", "sso_config_deleted", "scim_token_created", "scim_token_revoked",
    "scim_user_created", "scim_user_updated", "scim_user_deactivated", "scim_user_deleted",
    "scim_group_created", "scim_group_updated", "scim_group_deleted",
    "model_config_changed",
    # data lifecycle
    "erasure_requested", "erasure_completed", "retention_changed", "legal_hold_changed",
    # identity directory sync (Google Workspace / Entra ID; workflows/directory_sync.py)
    "directory_configured", "directory_removed", "directory_sync_started", "directory_synced",
    # audit and keys
    "audit_exported", "audit_verified", "dek_rotated", "secrets_reencrypted", "tenant_status_changed",
    "budget_changed",
    # admin console: model doctor, access review
    "model_doctor_run", "access_explained", "access_audience_viewed", "overshare_report_viewed",
    "access_probe_changed", "access_probes_run",
)
ACTIONS = ACCESS_ACTIONS + ADMIN_ACTIONS
ACTOR_KINDS = ("human", "service", "operator", "scim", "system")
QUERY_MAX = 2000
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
_pending: set[asyncio.Task] = set()
write_failures = 0  # rows that could not be written even after a retry (also logged in full)


def sane_request_id(value: str | None) -> str:
    """Honour an incoming X-Request-Id only if it is short and made of safe characters."""
    if value and _REQUEST_ID_RE.match(value):
        return value
    return uuid4().hex


class RequestIdMiddleware:
    """Pure ASGI (no BaseHTTPMiddleware: it breaks contextvars and SSE). Sets X-Request-Id on every response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        incoming = next((v.decode("latin-1") for k, v in scope["headers"] if k == b"x-request-id"), None)
        rid = sane_request_id(incoming)
        request_id_var.set(rid)

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"]
                headers.append((b"x-request-id", rid.encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_id)


def _row(p: Principal, action: str, query: str | None, run_id: Any, doc_ids: Iterable[str],
         denied_count: int) -> dict[str, Any]:
    return {"tenant_id": p.tenant_id, "actor_user_id": p.user_id, "actor_kind": p.kind, "key_id": p.key_id,
            "action": action, "query": (query[:QUERY_MAX] if query else None),
            "run_id": UUID(str(run_id)) if run_id else None, "doc_ids": list(dict.fromkeys(doc_ids)),
            "denied_count": int(denied_count), "request_id": request_id_var.get()}


async def insert(row: dict[str, Any]) -> None:
    """Insert one row (async, may raise). Used directly by workers; request handlers use log_access()."""
    async with db.tenant_conn(row["tenant_id"]) as conn:
        await conn.execute(
            "INSERT INTO access_log (tenant_id, actor_user_id, actor_kind, key_id, action, query, run_id, doc_ids, "
            "denied_count, request_id) VALUES (%(tenant_id)s, %(actor_user_id)s, %(actor_kind)s, %(key_id)s, "
            "%(action)s, %(query)s, %(run_id)s, %(doc_ids)s, %(denied_count)s, %(request_id)s)", row)


async def write(row: dict[str, Any]) -> bool:
    """Insert with one retry; never raises. On final failure the row is logged so it can be recovered."""
    global write_failures
    for attempt in (1, 2):
        try:
            await insert(row)
            return True
        except Exception as e:
            if attempt == 1:
                log.warning("audit insert failed, retrying: %s", e)
                await asyncio.sleep(0.2)
                continue
            write_failures += 1
            log.error("audit_write_failed %s error=%s", json.dumps(row, default=str), e)
    return False


def log_access(p: Principal, action: str, *, query: str | None = None, run_id: Any = None,
               doc_ids: Iterable[str] = (), denied_count: int = 0) -> None:
    """Record an access without blocking the request: schedules the insert and returns at once."""
    assert action in ACTIONS, action
    try:
        task = asyncio.get_running_loop().create_task(write(_row(p, action, query, run_id, doc_ids, denied_count)))
    except Exception:
        log.exception("audit_schedule_failed action=%s user=%s", action, p.user_id)
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain() -> None:
    """Wait for scheduled inserts (shutdown, tests)."""
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)


def _event_row(tenant_id: UUID | str, action: str, actor: Principal | None, actor_kind: str | None,
               target_type: str | None, target_id: Any, details: dict | None, query: str | None,
               doc_ids: Iterable[str]) -> dict[str, Any]:
    assert action in ACTIONS, action
    kind = actor_kind or (actor.kind if actor else "system")
    assert kind in ACTOR_KINDS, kind
    return {"tenant_id": UUID(str(tenant_id)), "actor_user_id": actor.user_id if actor else None,
            "actor_kind": kind, "key_id": actor.key_id if actor else None, "action": action,
            "query": (query[:QUERY_MAX] if query else None), "doc_ids": list(dict.fromkeys(doc_ids)),
            "request_id": request_id_var.get(), "target_type": target_type,
            "target_id": None if target_id is None else str(target_id),
            "details": Jsonb(details) if details is not None else None}


_EVENT_SQL = ("INSERT INTO access_log (tenant_id, actor_user_id, actor_kind, key_id, action, query, doc_ids, "
              "request_id, target_type, target_id, details) VALUES (%(tenant_id)s, %(actor_user_id)s, "
              "%(actor_kind)s, %(key_id)s, %(action)s, %(query)s, %(doc_ids)s, %(request_id)s, %(target_type)s, "
              "%(target_id)s, %(details)s) RETURNING id, seq")


async def record(conn, tenant_id: UUID | str, action: str, *, actor: Principal | None = None,
                 actor_kind: str | None = None, target_type: str | None = None, target_id: Any = None,
                 details: dict | None = None, query: str | None = None, doc_ids: Iterable[str] = ()) -> dict:
    """Insert an admin event on `conn` (the caller's transaction; a tenant_conn for `tenant_id` or system_conn).
    Raises on failure, so the change and its audit row commit together. -> {id, seq}. Never put secrets in
    `details`."""
    return await (await conn.execute(_EVENT_SQL, _event_row(
        tenant_id, action, actor, actor_kind, target_type, target_id, details, query, doc_ids))).fetchone()


def log_event(tenant_id: UUID | str, action: str, **kw) -> None:
    """Fire-and-forget variant of record() for paths without a transaction (retried once, logged on failure)."""
    row = _event_row(tenant_id, action, kw.pop("actor", None), kw.pop("actor_kind", None),
                     kw.pop("target_type", None), kw.pop("target_id", None), kw.pop("details", None),
                     kw.pop("query", None), kw.pop("doc_ids", ()))
    assert not kw, kw

    async def go() -> None:
        for attempt in (1, 2):
            try:
                async with db.tenant_conn(row["tenant_id"]) as conn:
                    await conn.execute(_EVENT_SQL, row)
                return
            except Exception as e:
                if attempt == 1:
                    await asyncio.sleep(0.2)
                    continue
                global write_failures
                write_failures += 1
                log.error("audit_write_failed %s error=%s", json.dumps(
                    {**row, "details": row["details"].obj if row["details"] else None}, default=str), e)

    try:
        task = asyncio.get_running_loop().create_task(go())
    except RuntimeError:
        log.exception("audit_schedule_failed action=%s", action)
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def log_run_completion(tenant_id: UUID | str, run_id: UUID | str) -> bool:
    """One row per completed chat/research run: the documents in its basis and retrieved set, attributed to the
    user, key and request that started it. Idempotent (activity retries), never raises. Called by agent_finalize."""
    try:
        async with db.tenant_conn(tenant_id) as conn:
            r = await (await conn.execute(
                "SELECT r.id, r.user_id, r.kind, r.input, r.basis, r.key_id, r.request_id, u.kind AS actor_kind "
                "FROM run r JOIN app_user u ON u.id = r.user_id WHERE r.id = %s AND r.status = 'completed'",
                (run_id,))).fetchone()
            if r is None:
                return False
            if await (await conn.execute(
                    "SELECT 1 FROM access_log WHERE run_id = %s AND action IN ('chat', 'research')",
                    (run_id,))).fetchone():
                return True
            retrieved = await (await conn.execute(
                "SELECT DISTINCT doc_id FROM run_retrieval WHERE run_id = %s ORDER BY doc_id", (run_id,))).fetchall()
        cited = [c["doc_id"] for fb in (r["basis"] or {}).values() for c in fb.get("citations") or []]
        inp = r["input"] or {}
        q = inp.get("message") if r["kind"] == "chat" else inp.get("input")
        if q is not None and not isinstance(q, str):
            q = json.dumps(q)
        return await write({
            "tenant_id": UUID(str(tenant_id)), "actor_user_id": r["user_id"], "actor_kind": r["actor_kind"],
            "key_id": r["key_id"], "action": r["kind"], "query": (q[:QUERY_MAX] if q else None), "run_id": r["id"],
            "doc_ids": list(dict.fromkeys([*cited, *(x["doc_id"] for x in retrieved)])), "denied_count": 0,
            "request_id": r["request_id"]})
    except Exception:
        log.exception("audit_completion_failed run=%s", run_id)
        return False
