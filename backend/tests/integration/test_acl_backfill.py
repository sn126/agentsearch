"""`agentsearch acl-backfill` on a tenant in the pre-graph state: flat group_membership without graph
rows, documents without acl_set ids, chunks projected without the acl_set field. Search keeps working on the old
projection (principal fallback), the backfill restores graph + sets and enqueues re-projection, and afterwards the
index filters on set ids."""
import uuid

import pytest

from agentsearch import acl, auth, db
from agentsearch.identity.backfill import backfill
from agentsearch.projector import run_once
from agentsearch.retrieval import search
from agentsearch.types import SearchRequest

from ._retrieval_seed import purge_tenant_index, seed_connector, seed_doc

pytestmark = pytest.mark.integration
Q = "Wombat procurement ledger reconciliation"


async def test_backfill_from_pre_identity_graph_state(tenant_factory):
    alice = await tenant_factory("alice@bf.test", ["finance"])
    tid = alice["tenant_id"]
    try:
        cid = await seed_connector(tid)
        fin = await seed_doc(tid, cid, "fin", "Finance ledger", f"{Q} for finance.", ["group:finance"])
        hr = await seed_doc(tid, cid, "hr", "HR ledger", f"{Q} for hr.", ["group:hr"])
        # pre-graph state (seed_doc indexed chunks without the acl_set field, like the old projector)
        async with db.system_conn() as conn:
            await conn.execute("UPDATE document SET acl_set_id = NULL WHERE tenant_id = %s", (tid,))
            await conn.execute("DELETE FROM principal WHERE tenant_id = %s", (tid,))
            await conn.execute("UPDATE outbox SET processed_at = now() WHERE tenant_id = %s", (tid,))
        p = await auth.principal_for_user(uuid.UUID(tid), uuid.UUID(alice["user_id"]))
        assert "group:finance" not in p.principals  # the graph is empty: nothing granted through groups
        dry = (await backfill(alice["tenant"], dry_run=True))[0]
        assert dry["dry_run"] and dry["documents_reassigned"] == 2
        async with db.system_conn() as conn:
            n = await (await conn.execute("SELECT count(*) AS n FROM principal WHERE tenant_id = %s", (tid,))).fetchone()
        assert n["n"] == 0  # rolled back

        rep = (await backfill(alice["tenant"], gc=True))[0]
        assert rep["documents_reassigned"] == 2 and rep["documents_without_acl"] == 0
        assert rep["reindex_pending"] == 2 and rep["groups"] == 1 and rep["users"] == 1
        assert rep["unresolved_principals"] == 1 and rep["unresolved_top"][0].startswith("group:hr")
        p = await auth.principal_for_user(uuid.UUID(tid), uuid.UUID(alice["user_id"]))
        assert "group:finance" in p.principals
        async with db.tenant_conn(tid) as conn:
            assert set(await acl.readable_docs(conn, p, [fin, hr])) == {fin}
        # old projection still answers (fallback branch), and Postgres re-checks it
        res = await search(p, SearchRequest(objective=Q))
        assert [r.doc_id for r in res.results] == [fin]
        # re-projection: chunks now carry acl_set; a second backfill finds nothing to do
        while await run_once(tenant_id=tid) > 0:
            pass
        res = await search(p, SearchRequest(objective=Q))
        assert [r.doc_id for r in res.results] == [fin] and res.stats["acl_dropped"] == 0
        again = (await backfill(alice["tenant"]))[0]
        assert again["documents_reassigned"] == 0 and again["reindex_enqueued"] == 0 and again["reindex_pending"] == 0
    finally:
        await purge_tenant_index(tid)
