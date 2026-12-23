"""Ingest writer with deny entries: raw document_acl keeps allow/deny rows, the document gets the
content-addressed acl_set at commit, identical ACLs share one set, and documents without deny keep the content
hash they had before deny existed (no re-versioning on upgrade)."""
import uuid

import pytest

from agentsearch import db
from agentsearch.ingest import writer

pytestmark = pytest.mark.integration


async def test_writer_deny_and_shared_sets(tenant_factory):
    info = await tenant_factory("w@acl.test", [])
    tid = info["tenant_id"]
    cid = str(uuid.uuid4())
    async with db.tenant_conn(tid) as conn:
        await conn.execute("INSERT INTO connector (id, tenant_id, kind, name) VALUES (%s, %s, 'files', 'w')", (cid, tid))
    assert writer.content_hash("t", ["a"], "x") == writer.content_hash("t", ["a"], "x", [])
    assert writer.content_hash("t", ["a"], "x") != writer.content_hash("t", ["a"], "x", ["b"])
    base = {"text": "hello", "title": "T"}
    assert await writer.upsert_document(tid, cid, {**base, "source_id": "a", "acl": ["group:eng", "user:u@x"],
                                                   "acl_deny": ["user:u@x", "group:contractors"]}) == "new"
    assert await writer.upsert_document(tid, cid, {**base, "source_id": "b", "acl": ["group:eng"],
                                                   "acl_deny": ["group:contractors", "user:u@x"]}) == "new"
    assert await writer.upsert_document(tid, cid, {**base, "source_id": "c", "acl": ["group:eng"]}) == "new"
    async with db.tenant_conn(tid) as conn:
        raw = {(r["doc_id"].split(":")[1], r["principal"], r["effect"]) for r in await (await conn.execute(
            "SELECT doc_id, principal, effect FROM document_acl")).fetchall()}
        sets = {r["source_id"]: (r["acl_set_id"], r["allow"], r["deny"]) for r in await (await conn.execute(
            "SELECT d.source_id, d.acl_set_id, s.allow, s.deny FROM document d JOIN acl_set s ON s.id = d.acl_set_id"
        )).fetchall()}
    assert ("a", "user:u@x", "deny") in raw and ("a", "user:u@x", "allow") not in raw
    assert sets["a"][0] == sets["b"][0]  # same effective ACL -> one shared set
    assert sets["a"][1:] == (["group:eng"], ["group:contractors", "user:u@x"])
    assert sets["c"][0] != sets["a"][0] and sets["c"][2] == []
    # a deny-only change is a new version and moves the document to another set
    assert await writer.upsert_document(tid, cid, {**base, "source_id": "c", "acl": ["group:eng"],
                                                   "acl_deny": ["user:v@x"]}) == "updated"
    async with db.tenant_conn(tid) as conn:
        r = await (await conn.execute("SELECT s.deny FROM document d JOIN acl_set s ON s.id = d.acl_set_id "
                                      "WHERE d.source_id = 'c'")).fetchone()
    assert r["deny"] == ["user:v@x"]
    assert await writer.delete_document(tid, cid, "c")
    async with db.tenant_conn(tid) as conn:
        r = await (await conn.execute("SELECT acl_set_id FROM document WHERE source_id = 'c'")).fetchone()
    assert r["acl_set_id"] is None  # deleted: no ACL rows, visible to nobody
