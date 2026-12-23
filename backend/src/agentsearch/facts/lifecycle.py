"""The fact layer's stores in the erasure purge registry (lifecycle/registry.py).

fact and doc_card rows are keyed by document and deleted with it. entity_alias has no document column: its names
come from party values in facts, so after the facts go, names that no remaining fact carries are dropped (order 60,
after the fact rows), and verify reports any alias left without a backing fact.
"""
from agentsearch import db
from agentsearch.facts.store import PURGE_TABLES
from agentsearch.lifecycle.registry import Store, Subject, register, table_store

for _table, _col in PURGE_TABLES:
    register(table_store(f"facts.{_table}", _table, column=_col, order=45,
                         note="fact layer: extracted values with quotes / per-document card"))

_ORPHANS = """FROM entity_alias a WHERE a.tenant_id = %s AND NOT EXISTS (
                SELECT 1 FROM fact f WHERE f.tenant_id = a.tenant_id AND (f.value_text = a.alias OR f.qualifier = a.alias))"""


async def _purge_aliases(s: Subject) -> int:
    async with db.system_conn() as conn:
        return (await conn.execute("DELETE " + _ORPHANS, (s.tenant_id,))).rowcount


async def _verify_aliases(s: Subject) -> int:
    async with db.system_conn() as conn:
        r = await (await conn.execute("SELECT count(*) AS n " + _ORPHANS, (s.tenant_id,))).fetchone()
        return int(r["n"])


register(Store("facts.entity_alias", "table", order=60, purge_document=_purge_aliases,
               verify_document=_verify_aliases,
               note="party-name clusters; names no remaining fact carries are dropped"))
