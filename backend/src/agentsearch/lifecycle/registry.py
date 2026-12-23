"""Purge registry: every store that can hold document- or user-derived data registers here.

A store names the tables it covers (`doc_tables`, `user_tables`), a purge handler per subject kind and a verify
query that returns what is left (0 after a purge). The erasure task runs the handlers in `order`; each handler is
idempotent (a resumed task may run it again) and returns how many rows/objects it removed or rewrote.

tests/integration/test_lifecycle_registry.py introspects the schema: a table with a document or user column
(DOC_COLUMNS / USER_COLUMNS) that no store covers and that is not in EXEMPT fails the suite. A new table holding
derived data (facts, aliases, mentions) registers in its own module and adds the module to MODULES:

    from agentsearch.lifecycle.registry import register, table_store
    register(table_store("fact", "fact"))                      # DELETE ... WHERE tenant_id = t AND doc_id = d
    register(table_store("fact_mention", "mention", column="doc_id", order=45))

Handlers that need more (evidence-counted GC of entities/edges, say) pass purge_document/verify_document directly.
"""
import importlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from agentsearch import db

SubjectKind = Literal["document", "user"]
# Column names that mean "this row is about a document" / "about a user".
DOC_COLUMNS = frozenset({"doc_id", "doc_ids", "document_id", "source_doc_id"})
USER_COLUMNS = frozenset({"user_id", "actor_user_id", "requester_user_id", "owner_user_id", "user_email", "email",
                          "actor_email", "requester_email"})
# Modules that register stores (imported once by load()). Add yours here.
MODULES = ["agentsearch.lifecycle.stores", "agentsearch.facts.lifecycle", "agentsearch.access.lifecycle"]


@dataclass
class Subject:
    """What one erasure request erases. `ref` is the `erased:<sha256>` replacement written where a row must stay."""
    kind: SubjectKind
    tenant_id: str
    request_id: str
    ref: str
    doc_id: str | None = None
    connector_id: str | None = None
    source_id: str | None = None
    user_id: str | None = None
    email: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


Handler = Callable[[Subject], Awaitable[int]]


@dataclass
class Store:
    name: str
    kind: str  # table | index | blob | stream | audit | cache
    order: int = 50
    doc_tables: tuple[str, ...] = ()
    user_tables: tuple[str, ...] = ()
    purge_document: Handler | None = None
    purge_user: Handler | None = None
    verify_document: Handler | None = None
    verify_user: Handler | None = None
    note: str = ""

    def purge(self, kind: SubjectKind) -> Handler | None:
        return self.purge_document if kind == "document" else self.purge_user

    def verify(self, kind: SubjectKind) -> Handler | None:
        return self.verify_document if kind == "document" else self.verify_user


STORES: dict[str, Store] = {}
# Tables with a document/user column that hold no derived content, with the reason (reviewed like code).
EXEMPT: dict[str, str] = {
    "erasure_request": "the erasure ledger itself: subject is cleared on completion, requested_by is the admin "
                       "(accountability)",
    "erasure_tombstone": "keyed by sha256 of the source id, holds no identifier or content",
    "retention_policy": "updated_by is the admin who set the policy (accountability)",
}
_loaded = False


def register(store: Store) -> Store:
    STORES[store.name] = store
    return store


def load() -> dict[str, Store]:
    global _loaded
    if not _loaded:
        for m in MODULES:
            importlib.import_module(m)
        _loaded = True
    return STORES


def ordered(kind: SubjectKind) -> list[Store]:
    return sorted((s for s in load().values() if s.purge(kind) is not None), key=lambda s: (s.order, s.name))


def covered_tables() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {"document": set(), "user": set()}
    for s in load().values():
        out["document"] |= set(s.doc_tables)
        out["user"] |= set(s.user_tables)
    return out


def table_store(name: str, table: str, column: str = "doc_id", order: int = 50, note: str = "") -> Store:
    """A store for a plain table whose rows are about one document: purge deletes them, verify counts them."""
    async def purge(s: Subject) -> int:
        async with db.system_conn() as conn:
            cur = await conn.execute(f"DELETE FROM {table} WHERE tenant_id = %s AND {column} = %s",
                                     (s.tenant_id, s.doc_id))
            return cur.rowcount

    async def verify(s: Subject) -> int:
        async with db.system_conn() as conn:
            r = await (await conn.execute(f"SELECT count(*) AS n FROM {table} WHERE tenant_id = %s AND {column} = %s",
                                          (s.tenant_id, s.doc_id))).fetchone()
            return int(r["n"])

    return Store(name, "table", order, doc_tables=(table,), purge_document=purge, verify_document=verify, note=note)
