"""`list_documents` against Postgres (permissions, deleted docs, RLS, stemming, cap) and workspace context."""
import uuid
from datetime import date

import pytest

from agentsearch import auth, db
from agentsearch.agent.listing import LIST_CAP, ListingQuery, list_documents
from agentsearch.agent.workspace import workspace_context
from agentsearch.cli import set_verified_domains

pytestmark = pytest.mark.integration


async def _p(info):
    return await auth.principal_for_user(uuid.UUID(info["tenant_id"]), uuid.UUID(info["user_id"]))


async def _connector(tid, kind="gdrive", name="Drive"):
    cid = str(uuid.uuid4())
    async with db.tenant_conn(tid) as conn:
        await conn.execute("INSERT INTO connector (id, tenant_id, kind, name) VALUES (%s, %s, %s, %s)",
                           (cid, tid, kind, name))
    return cid


async def _doc(tid, cid, key, title, acl, deleted=False, modified="2025-06-01", uri=None):
    doc_id = f"{cid}:{key}"
    async with db.tenant_conn(tid) as conn:
        await conn.execute(
            """INSERT INTO document (tenant_id, id, connector_id, source_id, title, uri, content_hash,
                                     source_updated_at, deleted) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (tid, doc_id, cid, key, title, uri or f"https://docs.google.com/document/d/{key}", uuid.uuid4().hex,
             modified, deleted))
        for pr in acl:
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s,%s,%s)",
                               (tid, doc_id, pr))
    return doc_id


async def _titles(p, **kw):
    total, docs = await list_documents(p, ListingQuery(**{"title_terms": [], **kw}))
    assert total >= len(docs)
    return total, sorted(d.title for d in docs)


async def test_listing_permissions_deleted_stemming_scope_and_rls(tenant_factory):
    alice = await tenant_factory("alice@acme.test", ["sales"])
    tid = alice["tenant_id"]
    bob = await tenant_factory("bob@acme.test", [], tenant=alice["tenant"])
    other = await tenant_factory("eve@other.test", [])  # another tenant with a matching title
    drive, files = await _connector(tid), await _connector(tid, "files", "share")
    await _doc(tid, drive, "f1", "Fenmoor Pilot Invoice", ["public"], modified="2024-03-02")
    await _doc(tid, drive, "f2", "Acme_Pilot_Sales_Agreement_Globex comments_2307", ["group:sales"])
    await _doc(tid, drive, "f3", "INVOICES 2025 (paid)", ["user:alice@acme.test"], modified="2025-02-01")
    await _doc(tid, drive, "f4", "Initech invoice", ["group:sales"], deleted=True)  # deleted: never listed
    await _doc(tid, drive, "f5", "Board invoice", ["group:board"])  # alice cannot read it
    await _doc(tid, files, "contracts/acme-msa.md", "Master services agreement", ["public"],
               uri="file:///srv/contracts/acme-msa.md")
    await _doc(other["tenant_id"], await _connector(other["tenant_id"]), "x", "Other tenant invoice", ["public"])

    pa, pb = await _p(alice), await _p(bob)
    assert await _titles(pa, title_terms=["invoices"]) == (2, ["Fenmoor Pilot Invoice", "INVOICES 2025 (paid)"])
    assert await _titles(pb, title_terms=["invoice"]) == (1, ["Fenmoor Pilot Invoice"])
    # phrase words match across separators; a files path counts as part of the title
    assert (await _titles(pa, title_terms=["sales agreements"]))[1] == [
        "Acme_Pilot_Sales_Agreement_Globex comments_2307"]
    assert (await _titles(pa, title_terms=["contracts"]))[1] == ["Master services agreement"]
    assert (await _titles(pb, title_terms=["sales agreement"]))[0] == 0
    # everything alice may read (no terms), newest first; never the deleted, unreadable or other-tenant docs
    total, docs = await list_documents(pa, ListingQuery(title_terms=[]))
    assert total == 4 and "Board invoice" not in {d.title for d in docs} and "Initech invoice" not in {
        d.title for d in docs}
    assert docs[-1].title == "Fenmoor Pilot Invoice" and docs[-1].connector_kind == "gdrive"
    # filters: source, connector scope, dates, type
    assert (await _titles(pa, source="files"))[1] == ["Master services agreement"]
    assert (await _titles(pa, source="Google Drive"))[0] == 3
    assert (await _titles(pa, connector_ids=[files]))[0] == 1
    assert (await _titles(pa, modified_before=date(2024, 3, 2)))[1] == [
        "Fenmoor Pilot Invoice"]
    assert (await _titles(pa, modified_after=date(2025, 1, 1)))[0] == 3
    assert (await _titles(pa, doc_type="document"))[0] == 4
    assert (await _titles(pa, doc_type="pdf"))[0] == 0


async def test_listing_cap_and_exact_total(tenant_factory):
    alice = await tenant_factory("alice@acme.test", [])
    tid = alice["tenant_id"]
    cid = await _connector(tid)
    async with db.tenant_conn(tid) as conn:
        for i in range(LIST_CAP + 5):
            await conn.execute(
                """INSERT INTO document (tenant_id, id, connector_id, source_id, title, content_hash)
                   VALUES (%s, %s, %s, %s, %s, 'h')""", (tid, f"{cid}:{i}", cid, str(i), f"Invoice {i}"))
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, 'public')",
                               (tid, f"{cid}:{i}"))
    p = await _p(alice)
    total, docs = await list_documents(p, ListingQuery(title_terms=["invoice"]))
    assert total == LIST_CAP + 5 and len(docs) == LIST_CAP
    total, docs = await list_documents(p, ListingQuery(title_terms=["invoice"], cap=10))
    assert total == LIST_CAP + 5 and len(docs) == 10


async def test_workspace_context(tenant_factory):
    name = f"ws-{uuid.uuid4().hex[:8]}"
    alice = await tenant_factory("alice@example.test", [], tenant=name)
    await tenant_factory("bob@outlook.com", [], tenant=name)
    await _connector(alice["tenant_id"])
    txt = await workspace_context(alice["tenant_id"])
    assert f"workspace '{name}' (email domain example.test; documents from Google Drive)" in txt
    await set_verified_domains(name, ["example.org"])
    assert "email domain example.org;" in await workspace_context(alice["tenant_id"])
    assert await workspace_context(str(uuid.uuid4())) == ""
