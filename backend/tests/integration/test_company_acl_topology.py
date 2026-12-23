"""Leak fixtures of the synthetic company drive (evals/company, extended with nested groups and deny), checked deterministically without ingest or an LLM: the ground truth's users, direct groups, nested groups
and per-document allow/deny lists are loaded through the product's own paths (cli.bootstrap, cli.group_nest,
document_acl), and for every user the Postgres check, the listing SQL, R(u), and the real recall of every configured
chunk index (Postgres chunk_index SQL, OpenSearch filter)
must select exactly the documents the ground truth says that user may read. Zero leaks, zero misses."""
import uuid

import pytest
from projector_support import visible_in_index

from agentsearch import acl, cli, db, index
from agentsearch.agent.listing import LIST_CAP, ListingQuery, build_sql
from agentsearch.config import settings
from agentsearch.evals.company import Truth
from agentsearch.index.mappings import ensure_indices, os_client
from agentsearch.projector import run_once
from agentsearch.retrieval.search import _filter

pytestmark = pytest.mark.integration


async def test_company_drive_acl_topology_zero_leaks():
    truth = Truth()
    assert truth.t["nested_groups"] and any(d["deny"] for d in truth.docs.values())
    if "opensearch" in index.configured():
        await ensure_indices()
    tenant = f"t-company-{uuid.uuid4().hex[:8]}"
    users = {u: await cli.bootstrap(tenant, v["email"], v["groups"], v["role"]) for u, v in truth.users.items()}
    tid = next(iter(users.values()))["tenant_id"]
    try:
        for child, parents in truth.t["nested_groups"].items():
            for parent in parents:
                await cli.group_nest(tenant, parent, child)
        await cli.set_verified_domains(tenant, [truth.t["domain"]])
        async with db.tenant_conn(tid) as conn:
            cid = (await (await conn.execute(
                "INSERT INTO connector (tenant_id, kind, name) VALUES (%s, 'files', 'company') RETURNING id",
                (tid,))).fetchone())["id"]
            for path, d in truth.docs.items():
                did = f"{cid}:{path}"
                await conn.execute(
                    "INSERT INTO document (tenant_id, id, connector_id, source_id, title, version, content_hash) "
                    "VALUES (%s, %s, %s, %s, %s, 1, 'h')", (tid, did, cid, path, d["title"]))
                await conn.execute(
                    "INSERT INTO chunk (tenant_id, doc_id, doc_version, ordinal, chunk_id, text, embedding) "
                    "VALUES (%s, %s, 1, 0, %s, %s, %s)", (tid, did, f"{did}#1#0", d["title"], [0.0] * 383 + [1.0]))
                for p in set(d["acl"]) - set(d["deny"]):
                    await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, %s)",
                                       (tid, did, p))
                for p in d["deny"]:
                    await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal, effect) "
                                       "VALUES (%s, %s, %s, 'deny')", (tid, did, p))
        while await run_once(tenant_id=tid) > 0:
            pass
        all_ids = [f"{cid}:{p}" for p in truth.docs]
        for u, info in users.items():
            want = truth.readable_set(u)
            async with db.tenant_conn(tid) as conn:
                p = await acl.principals_for(conn, uuid.UUID(tid), uuid.UUID(info["user_id"]))
                assert set(p.principals) == set(truth.users[u]["principals"]), u
                got = {k.split(":", 1)[1] for k in await acl.readable_docs(conn, p, all_ids)}
                sql, params = build_sql(p, ListingQuery(title_terms=[], cap=LIST_CAP))
                listed = {r["id"].split(":", 1)[1] for r in await (await conn.execute(sql, params)).fetchall()}
                sets = await acl.visible_set_ids(conn, p)
            views = [("postgres", got), ("listing", listed)]
            if "opensearch" in index.writer_names():
                res = await os_client().search(index=settings().chunks_index, body={
                    "size": 500, "_source": ["doc_id"], "query": {"bool": {"filter": _filter(p, None, sets)}}})
                views.append(("opensearch filter", {h["_source"]["doc_id"].split(":", 1)[1]
                                                    for h in res["hits"]["hits"]}))
            for backend in index.writer_names():
                views.append((f"{backend} recall", {k.split(":", 1)[1] for k in await visible_in_index(p, backend)}))
            for name, have in views:
                assert not have - want, f"{u}: LEAK via {name}: {sorted(have - want)[:5]}"
                assert not want - have, f"{u}: {name} misses readable docs: {sorted(want - have)[:5]}"
        # the deny and nesting cases are really exercised
        assert not any(p.startswith("finance/reports/") for p in truth.readable_set("fiona"))
        assert any(p.startswith("finance/invoices/") for p in truth.readable_set("fiona"))
        assert not any(p.startswith("sales/") for p in truth.readable_set("tom"))
        assert any(p.startswith("customers/") for p in truth.readable_set("tom"))
        assert any(p.startswith("legal/") for p in truth.readable_set("leo"))
    finally:
        for ix in index.writers():
            await ix.drop_tenant(tid)
        async with db.system_conn() as conn:
            await conn.execute("DELETE FROM tenant WHERE name = %s", (tenant,))
