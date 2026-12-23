"""Drive "anyone at <domain>" sharing must not widen to every workspace member."""
import uuid

import pytest

from agentsearch import auth, db
from agentsearch.cli import resync_acl, set_verified_domains
from agentsearch.retrieval import search
from agentsearch.types import SearchRequest

from ._retrieval_seed import purge_tenant_index, seed_connector, seed_doc

pytestmark = pytest.mark.integration

Q = "Quokka migration budget forecast"


@pytest.fixture
async def tenants_cleanup():
    ids: list[str] = []
    yield ids
    for t in ids:
        await purge_tenant_index(t)


async def _p(info):
    return await auth.principal_for_user(uuid.UUID(info["tenant_id"]), uuid.UUID(info["user_id"]))


async def test_principals_for_domain_only_when_verified(tenant_factory):
    alice = await tenant_factory("alice@acme.test", [])
    mallory = await tenant_factory("mallory@gmail.test", [], tenant=alice["tenant"])
    assert not any(x.startswith("domain:") for x in (await _p(alice)).principals)
    assert await set_verified_domains(alice["tenant"], ["ACME.test"]) == ["acme.test"]
    assert "domain:acme.test" in (await _p(alice)).principals
    assert not any(x.startswith("domain:") for x in (await _p(mallory)).principals)
    await set_verified_domains(alice["tenant"], [])
    assert "domain:acme.test" not in (await _p(alice)).principals


async def test_domain_shared_doc_hidden_from_outside_member(tenant_factory, tenants_cleanup):
    alice = await tenant_factory("alice@acme.test", [])
    tid = alice["tenant_id"]
    tenants_cleanup.append(tid)
    mallory = await tenant_factory("mallory@gmail.test", [], tenant=alice["tenant"])
    cid = await seed_connector(tid)
    await seed_doc(tid, cid, "dom", "Domain memo", f"{Q} shared with anyone at acme.", ["domain:acme.test"])
    await seed_doc(tid, cid, "pub", "Public memo", f"{Q} public on the web.", ["public"])
    req = SearchRequest(objective=Q)

    async def keys(info):
        return {x.doc_id.split(":")[1] for x in (await search(await _p(info), req)).results}

    assert await keys(alice) == {"pub"}  # domain not verified: nobody inherits domain sharing
    await set_verified_domains(alice["tenant"], ["acme.test"])
    assert await keys(alice) == {"pub", "dom"}
    assert await keys(mallory) == {"pub"}


async def test_resync_acl_clears_checkpoint(tenant_factory):
    alice = await tenant_factory("alice@acme.test", [])
    tid = alice["tenant_id"]
    cid = await seed_connector(tid)
    async with db.tenant_conn(tid) as conn:
        await conn.execute("UPDATE connector SET checkpoint = '{\"mode\": \"changes\"}'::jsonb WHERE id = %s", (cid,))
        await conn.execute("INSERT INTO sync_run (tenant_id, connector_id, workflow_id) VALUES (%s, %s, 'w')",
                           (tid, cid))
    with pytest.raises(SystemExit):  # a running sync would write its checkpoint back
        await resync_acl(alice["tenant"], cid, start=False, force=False)
    out = await resync_acl(alice["tenant"], "seed", start=False, force=True)
    assert out["connector_id"] == cid and out["checkpoint"] == "cleared"
    async with db.tenant_conn(tid) as conn:
        row = await (await conn.execute("SELECT checkpoint FROM connector WHERE id = %s", (cid,))).fetchone()
    assert row["checkpoint"] is None
