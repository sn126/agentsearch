import uuid

import httpx
import pytest

from agentsearch import auth, db
from agentsearch.api.app import create_app
from agentsearch.retrieval import extract, search
from agentsearch.types import ExtractRequest, SearchRequest

from ._retrieval_seed import pg_mutate_silently, purge_tenant_index, seed_connector, seed_doc

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("search_backend")]

SALES = ("The quarterly revenue of the Zephyr division grew twelve percent. " * 1
         + "Marketing spent less on billboards this year. ")


@pytest.fixture
async def tenants_cleanup():
    ids: list[str] = []
    yield ids
    for t in ids:
        await purge_tenant_index(t)


async def _principal(info):
    return await auth.principal_for_user(uuid.UUID(info["tenant_id"]), uuid.UUID(info["user_id"]))


async def _setup(tenant_factory, cleanup, groups):
    a = await tenant_factory("alice@acme.test", groups)
    cleanup.append(a["tenant_id"])
    return a, await seed_connector(a["tenant_id"])


async def test_acl_filter(tenant_factory, tenants_cleanup):
    alice, cid = await _setup(tenant_factory, tenants_cleanup, ["eng"])
    tid = alice["tenant_id"]
    await seed_doc(tid, cid, "pub", "Public memo", "Zephyr quarterly revenue public summary.", ["public"])
    await seed_doc(tid, cid, "sec", "Secret memo", "Zephyr quarterly revenue secret numbers.", ["group:eng"])
    bob = await tenant_factory("bob@acme.test", [], tenant=alice["tenant"])
    r_alice = await search(await _principal(alice), SearchRequest(objective="Zephyr quarterly revenue"))
    r_bob = await search(await _principal(bob), SearchRequest(objective="Zephyr quarterly revenue"))
    assert {x.doc_id.split(":")[1] for x in r_alice.results} == {"pub", "sec"}
    assert {x.doc_id.split(":")[1] for x in r_bob.results} == {"pub"}


async def test_index_lag_acl_revoked_in_pg(tenant_factory, tenants_cleanup):
    """Index still lists group:eng on the chunk; Postgres ACL no longer grants it -> dropped, counted."""
    alice, cid = await _setup(tenant_factory, tenants_cleanup, ["eng"])
    tid = alice["tenant_id"]
    await seed_doc(tid, cid, "sec", "Secret", "Zephyr quarterly revenue secret numbers.", ["group:eng"])
    p = await _principal(alice)
    req = SearchRequest(objective="Zephyr quarterly revenue", mode="fast")
    assert len((await search(p, req)).results) == 1
    await pg_mutate_silently(tid, [  # revoke in Postgres only (projector never sees it)
        ("DELETE FROM document_acl WHERE doc_id = %s", (f"{cid}:sec",)),
        ("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s,%s,'user:other@x')",
         (tid, f"{cid}:sec"))])
    r = await search(p, req)
    assert r.results == [] and r.stats["acl_dropped"] >= 1


async def test_membership_revoked_between_requests(tenant_factory, tenants_cleanup):
    """Group removed in Postgres: a freshly expanded principal no longer matches; stale index ACL is harmless."""
    alice, cid = await _setup(tenant_factory, tenants_cleanup, ["eng"])
    tid = alice["tenant_id"]
    await seed_doc(tid, cid, "sec", "Secret", "Zephyr quarterly revenue secret numbers.", ["group:eng"])
    async with db.system_conn() as conn:
        await conn.execute("DELETE FROM group_membership WHERE tenant_id=%s AND user_email=%s",
                           (tid, "alice@acme.test"))
    r = await search(await _principal(alice), SearchRequest(objective="Zephyr quarterly revenue"))
    assert r.results == []


async def test_index_lag_document_acl_rows_removed(tenant_factory, tenants_cleanup):
    alice, cid = await _setup(tenant_factory, tenants_cleanup, ["eng"])
    tid = alice["tenant_id"]
    doc = await seed_doc(tid, cid, "sec", "Secret", "Zephyr quarterly revenue secret.", ["group:eng"])
    await pg_mutate_silently(tid, [("DELETE FROM document_acl WHERE doc_id = %s", (doc,))])
    r = await search(await _principal(alice), SearchRequest(objective="Zephyr quarterly revenue"))
    assert r.results == [] and r.stats["acl_dropped"] == 1


async def test_stale_version_dropped(tenant_factory, tenants_cleanup):
    alice, cid = await _setup(tenant_factory, tenants_cleanup, [])
    tid = alice["tenant_id"]
    doc = await seed_doc(tid, cid, "d", "Doc", "Zephyr quarterly revenue old text.", ["public"])
    await pg_mutate_silently(tid, [("UPDATE document SET version = 2 WHERE id = %s", (doc,))])
    r = await search(await _principal(alice), SearchRequest(objective="Zephyr quarterly revenue"))
    assert r.results == [] and r.stats["stale_dropped"] == 1 and r.stats["acl_dropped"] == 0


async def test_tenant_isolation(tenant_factory, tenants_cleanup):
    a, ca = await _setup(tenant_factory, tenants_cleanup, [])
    b, cb = await _setup(tenant_factory, tenants_cleanup, [])
    await seed_doc(a["tenant_id"], ca, "x", "A doc", "Zephyr quarterly revenue of tenant A.", ["public"])
    await seed_doc(b["tenant_id"], cb, "y", "B doc", "Zephyr quarterly revenue of tenant B.", ["public"])
    for mode in ("fast", "balanced"):
        ra = await search(await _principal(a), SearchRequest(objective="Zephyr quarterly revenue", mode=mode))
        assert [x.doc_id for x in ra.results] == [f"{ca}:x"]
        rb = await search(await _principal(b), SearchRequest(objective="Zephyr quarterly revenue", mode=mode))
        assert [x.doc_id for x in rb.results] == [f"{cb}:y"]


async def test_connector_policy_filter(tenant_factory, tenants_cleanup):
    a, c1 = await _setup(tenant_factory, tenants_cleanup, [])
    c2 = await seed_connector(a["tenant_id"])
    await seed_doc(a["tenant_id"], c1, "one", "One", "Zephyr quarterly revenue one.", ["public"])
    await seed_doc(a["tenant_id"], c2, "two", "Two", "Zephyr quarterly revenue two.", ["public"])
    p = await _principal(a)
    r = await search(p, SearchRequest(objective="Zephyr quarterly revenue", connector_ids=[c2]))
    assert [x.doc_id for x in r.results] == [f"{c2}:two"]
    r = await search(p, SearchRequest(objective="Zephyr quarterly revenue"))
    assert len(r.results) == 2
    r = await search(p, SearchRequest(objective="Zephyr quarterly revenue", connector_ids=[]))
    assert r.results == []


async def test_modes_differ_in_excerpt_length_and_bounds(tenant_factory, tenants_cleanup):
    a, cid = await _setup(tenant_factory, tenants_cleanup, [])
    filler = [f"Filler sentence number {i} talks about office plants and weather." for i in range(150)]
    filler[90] = "The Zephyr division quarterly revenue grew twelve percent year over year."
    filler[120] = "Zephyr quarterly revenue forecasts were revised upward by the finance team."
    text = " ".join(filler)
    chunks = [" ".join(filler[i : i + 25]) for i in range(0, 150, 25)]
    await seed_doc(a["tenant_id"], cid, "long", "Annual report", text, ["public"], chunks=chunks)
    p = await _principal(a)
    lens = {}
    for mode, budget in (("fast", 120), ("balanced", 250), ("deep", 500)):
        r = await search(p, SearchRequest(objective="Zephyr quarterly revenue growth", mode=mode))
        ex = r.results[0].excerpt
        lens[mode] = len(ex.split())
        assert len(ex.replace("…", " ").split()) * 1.3 <= budget + 1
        assert {"total", "recall", "acl_check", "rerank", "excerpts"} <= set(r.timings_ms)
    assert lens["fast"] < lens["balanced"] < lens["deep"] or lens["fast"] < lens["deep"]
    rb = await search(p, SearchRequest(objective="Zephyr quarterly revenue growth", mode="balanced"))
    assert "Zephyr division quarterly revenue" in rb.results[0].excerpt
    assert len(rb.results[0].chunk_ids) <= 3


async def test_extract(tenant_factory, tenants_cleanup):
    alice, cid = await _setup(tenant_factory, tenants_cleanup, ["eng"])
    tid = alice["tenant_id"]
    pub = await seed_doc(tid, cid, "pub", "Pub", SALES, ["public"])
    sec = await seed_doc(tid, cid, "sec", "Sec", "Secret stuff here.", ["group:eng"])
    bob = await tenant_factory("bob@acme.test", [], tenant=alice["tenant"])
    pb = await _principal(bob)
    res = await extract(pb, ExtractRequest(doc_ids=[sec, pub, "nope:missing"]))
    assert [(r.doc_id, r.status) for r in res] == [(sec, "not_found"), (pub, "ok"), ("nope:missing", "not_found")]
    assert res[0].content is None and res[1].doc_version == 1
    full = await extract(pb, ExtractRequest(doc_ids=[pub], full=True))
    assert full[0].content == SALES
    obj = await extract(pb, ExtractRequest(doc_ids=[pub], objective="quarterly revenue"))
    assert "quarterly revenue" in obj[0].content
    pa = await _principal(alice)
    assert (await extract(pa, ExtractRequest(doc_ids=[sec])))[0].status == "ok"


async def test_http_endpoints(tenant_factory, tenants_cleanup):
    a, cid = await _setup(tenant_factory, tenants_cleanup, [])
    doc = await seed_doc(a["tenant_id"], cid, "d", "Doc", SALES, ["public"])
    app = create_app()
    h = {"Authorization": f"Bearer {a['api_key']}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/search", json={"objective": "Zephyr revenue", "mode": "fast"}, headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["results"][0]["doc_id"] == doc
        r = await c.post("/v1/extract", json={"doc_ids": [doc, "zzz"]}, headers=h)
        assert [x["status"] for x in r.json()["results"]] == ["ok", "not_found"]
        assert (await c.post("/v1/search", json={"objective": "x"})).status_code == 401
