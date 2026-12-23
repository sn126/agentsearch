"""Fact layer end to end on the synthetic company drive (evals/company), with the drive's real ACL topology (nested
groups, deny): documents with text are loaded through the product's paths, extracted by the facts.extract task
(T0: rules, no LLM), and query_documents is checked for every user: the records behind every count are exactly the
visible documents of that type (no leaks, no misses), coverage counts only visible documents, names that occur only
in hidden documents never surface, deleted and stale versions are not served, the writer enqueues extraction for
new versions, an ACL-only change carries facts forward, and purge_document erases the derived rows."""
import uuid
from datetime import UTC, datetime

import pytest

from agentsearch import acl, cli, db
from agentsearch.agent import tools as T
from agentsearch.evals.company import Truth
from agentsearch.facts import normalize as N
from agentsearch.facts import query as Q
from agentsearch.facts import store, tasks
from agentsearch.facts.schemas import SCHEMAS

pytestmark = pytest.mark.integration
TEXTS = {d["path"]: d for d in __import__("agentsearch.evals.facts", fromlist=["load"]).load()[0]["docs"]}
GOLD = __import__("agentsearch.evals.facts", fromlist=["load"]).load()[1]


class Ctx:
    def __init__(self, tid, doc_id, version, attempt=1):
        self.id, self.tenant_id, self.attempt, self.max_attempts = str(uuid.uuid4()), tid, attempt, 3
        self.payload = {"doc_id": doc_id, "version": version}


async def _setup():
    truth = Truth()
    tenant = f"t-facts-{uuid.uuid4().hex[:8]}"
    users = {u: await cli.bootstrap(tenant, v["email"], v["groups"], v["role"]) for u, v in truth.users.items()}
    tid = next(iter(users.values()))["tenant_id"]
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
                "INSERT INTO document_version (tenant_id, doc_id, version, content_hash, text) "
                "VALUES (%s, %s, 1, 'h', %s)", (tid, did, TEXTS[path]["text"]))
            for p in set(d["acl"]) - set(d["deny"]):
                await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, %s)",
                                   (tid, did, p))
            for p in d["deny"]:
                await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal, effect) "
                                   "VALUES (%s, %s, %s, 'deny')", (tid, did, p))
    for path in truth.docs:
        out = await tasks.run_extract(Ctx(tid, f"{cid}:{path}", 1))
        assert out.get("written"), (path, out)
    return truth, tenant, tid, cid, users


async def _principal(tid, info):
    async with db.tenant_conn(tid) as conn:
        return await acl.principals_for(conn, uuid.UUID(tid), uuid.UUID(info["user_id"]))


async def test_query_documents_is_acl_exact_for_every_user():
    truth, tenant, tid, cid, users = await _setup()
    types = {p: g["doc_type"] for p, g in GOLD["docs"].items()}
    checked = 0
    for u, info in users.items():
        p = await _principal(tid, info)
        want = truth.readable_set(u)
        hidden = set(truth.docs) - want
        for t in Q.QUERY_TYPES:
            res = await T._query_documents(p, Q.QueryInput(doc_type=t, limit=200), [str(cid)])
            got = {d.doc_id.split(":", 1)[1] for r in res.records for d in r.docs}
            exp = {x for x in want if types.get(x) == t}
            assert not got - want, f"{u}/{t}: LEAK {sorted(got - want)[:5]}"
            assert got == exp, f"{u}/{t}: misses {sorted(exp - got)[:5]}"
            assert res.coverage["typed"] == len(exp) and res.coverage["visible"] == len(want), (u, t)
            # every quote behind a shown value occurs in one of the record's own (visible) documents
            for r in res.records:
                texts = [N.key(TEXTS[d.doc_id.split(":", 1)[1]]["text"]) for d in r.docs]
                for vs in r.values.values():
                    for v in vs:
                        assert not v.quote or any(N.key(v.quote) in t for t in texts), (u, t, v.quote)
            assert hidden is not None
            checked += 1
    assert checked == len(users) * len(Q.QUERY_TYPES)


async def test_hidden_only_party_names_do_not_bridge_or_surface():
    truth, tenant, tid, cid, users = await _setup()
    # fiona cannot read finance/reports; pick a user and a party that occurs only in documents they cannot read
    for u, info in users.items():
        p = await _principal(tid, info)
        want = truth.readable_set(u)
        async with db.tenant_conn(tid) as conn:
            rows = await (await conn.execute(
                "SELECT DISTINCT f.value_text, d.source_id FROM fact f JOIN document d ON d.id = f.doc_id "
                "WHERE f.kind = 'party' AND f.verified")).fetchall()
        by_name: dict[str, set[str]] = {}
        for r in rows:
            by_name.setdefault(r["value_text"], set()).add(r["source_id"])
        only_hidden = [n for n, srcs in by_name.items() if not srcs & want]
        for name in only_hidden[:5]:
            for t in ("contract", "invoice"):
                res = await T._query_documents(p, Q.QueryInput(doc_type=t, filters=[
                    Q.Filter(field="party" if t == "contract" else "customer", op="eq", value=name)]), [str(cid)])
                leaked = {d.doc_id.split(":", 1)[1] for r in res.records for d in r.docs} - want
                assert not leaked, f"{u}: {name} leaked {leaked}"
                txt = Q.format_result(res, {}, 100)
                # the hidden-only spelling may appear only where a visible document itself contains it
                assert name not in txt or any(name in TEXTS[x]["text"] or name in truth.docs[x]["title"]
                                              for x in want), (u, name)


async def test_versions_deletion_reextraction_and_purge(monkeypatch):
    truth, tenant, tid, cid, users = await _setup()
    maria = await _principal(tid, users["maria"])
    path = next(p for p in truth.readable_set("maria") if GOLD["docs"][p]["doc_type"] == "invoice")
    did = f"{cid}:{path}"
    q = Q.QueryInput(doc_type="invoice", limit=200)

    def ids(res):
        return {d.doc_id for r in res.records for d in r.docs}

    assert did in ids(await T._query_documents(maria, q, [str(cid)]))
    # a new version written by the writer: the old card is stale (not served) and extraction is enqueued
    from agentsearch import tei
    from agentsearch.ingest.writer import upsert_document

    async def embed(xs, batch=None):
        return [[0.0] * 383 + [1.0] for _ in xs]

    monkeypatch.setattr(tei, "embed", embed)
    d = truth.docs[path]
    await upsert_document(tid, cid, {"source_id": path, "title": d["title"],
                                     "text": TEXTS[path]["text"] + "\nNote: reissued.",
                                     "acl": sorted(set(d["acl"]) - set(d["deny"])), "acl_deny": sorted(d["deny"]),
                                     "source_updated_at": datetime.now(UTC).isoformat()})
    async with db.tenant_conn(tid) as conn:
        v = (await (await conn.execute("SELECT version FROM document WHERE id = %s", (did,))).fetchone())["version"]
        task = await (await conn.execute(
            "SELECT payload FROM task WHERE kind = 'facts.extract' AND payload->>'doc_id' = %s "
            "ORDER BY created_at DESC LIMIT 1", (did,))).fetchone()
    assert v == 2 and task and task["payload"]["version"] == 2
    res = await T._query_documents(maria, q, [str(cid)])
    assert did not in ids(res) and res.coverage["pending"] >= 1
    out = await tasks.run_extract(Ctx(tid, did, 2))
    assert out["written"]
    assert did in ids(await T._query_documents(maria, q, [str(cid)]))
    # an ACL-only change (same text) carries the facts forward without re-extracting
    async with db.tenant_conn(tid) as conn:
        await conn.execute("UPDATE document SET version = 3 WHERE id = %s", (did,))
        await conn.execute("INSERT INTO document_version (tenant_id, doc_id, version, content_hash, text) "
                           "SELECT tenant_id, doc_id, 3, content_hash, text FROM document_version "
                           "WHERE doc_id = %s AND version = 2", (did,))
    assert (await tasks.run_extract(Ctx(tid, did, 3))) == {"carried_forward": True}
    assert did in ids(await T._query_documents(maria, q, [str(cid)]))
    # deleted documents are never served
    async with db.tenant_conn(tid) as conn:
        await conn.execute("UPDATE document SET deleted = true WHERE id = %s", (did,))
    assert did not in ids(await T._query_documents(maria, q, [str(cid)]))
    # purge (the purge registry) erases the derived rows
    async with db.tenant_conn(tid) as conn:
        n = await store.purge_document(conn, tid, did)
        left = await (await conn.execute("SELECT count(*) AS c FROM fact WHERE doc_id = %s", (did,))).fetchone()
    assert n["fact"] > 0 and n["doc_card"] == 1 and left["c"] == 0


async def test_backfill_queues_missing_and_stale_cards_idempotently():
    truth, tenant, tid, cid, users = await _setup()
    assert (await tasks.backfill(tenant, dry_run=True))["documents"] == 0  # everything current
    async with db.tenant_conn(tid) as conn:
        await conn.execute("UPDATE doc_card SET pipeline = 'old' WHERE doc_id IN "
                           "(SELECT doc_id FROM doc_card ORDER BY doc_id LIMIT 3)")
    r = await tasks.backfill(tenant)
    assert r["documents"] == 3 and r["queued"] == 3
    r2 = await tasks.backfill(tenant)
    async with db.tenant_conn(tid) as conn:
        n = await (await conn.execute("SELECT count(*) AS c FROM task WHERE kind = 'facts.extract' "
                                      "AND payload->>'reason' = 'backfill'")).fetchone()
    assert r2["queued"] == 3 and n["c"] == 3  # idempotent per (doc, version, pipeline)
    st = await tasks.status(tenant)
    assert sum(r["documents"] for r in st) == len(truth.docs)
    assert {r["doc_type"] for r in st} <= set(SCHEMAS) | {"other", "(none)"}
