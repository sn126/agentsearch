"""Data lifecycle: erasure and retention. See docs/data-lifecycle.md.

- registry.py: every store that can hold document- or user-derived data registers a purge handler (and a verify
  query); a schema-introspection test fails when a table with doc/user columns is not covered.
- stores.py: the built-in stores (Postgres tables, chunk index backends, object store, Valkey run streams, audit).
- pipeline.py: filing erasure requests (phase 1: invisible at once) and the `erasure` task (phase 2: purge every
  store, resumable, then a receipt with per-store counts and a digest).
- retention.py: per tenant/connector retention policies, run daily as task `retention`.
- scan.py: raw search for a string across every table, Valkey, OpenSearch and the object store (the erasure gate).
"""
import hashlib
from datetime import UTC, datetime, timedelta

ERASED_PREFIX = "erased:"
_offset = timedelta(0)


def now() -> datetime:
    """The lifecycle clock: wall time plus a test offset (retention cut-offs and SLA checks use it)."""
    return datetime.now(UTC) + _offset


def advance(**kw: float) -> None:
    """Tests: move the lifecycle clock forward (`advance(hours=25)`)."""
    global _offset
    _offset += timedelta(**kw)


def reset_clock() -> None:
    global _offset
    _offset = timedelta(0)


def key(tenant_id, value: str) -> str:
    """sha256 of a tenant-scoped identifier: what receipts, tombstones and redacted audit rows keep instead of a
    document id, source id or email (those can carry names and paths)."""
    return hashlib.sha256(f"{tenant_id}|{value}".encode()).hexdigest()


def erased_ref(tenant_id, value: str) -> str:
    return ERASED_PREFIX + key(tenant_id, value)
