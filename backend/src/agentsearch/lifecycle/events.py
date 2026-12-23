"""Audit events of the data lifecycle (erasure_requested, erasure_completed, retention_changed, legal_hold_changed).

Written with `audit.record` on the caller's transaction, so the event commits or rolls back with the
change it describes. `actor` is the admin's principal; without one the event is attributed to the system (sync
source deletions, retention passes, the erasure worker).
"""
from typing import Any

from agentsearch import audit
from agentsearch.types import Principal


async def emit(conn, tenant_id: Any, action: str, *, actor: Principal | None = None, target_type: str | None = None,
               target_id: str | None = None, details: dict[str, Any] | None = None) -> None:
    await audit.record(conn, tenant_id, action, actor=actor, actor_kind=None if actor else "system",
                       target_type=target_type, target_id=target_id, details=details or {})
