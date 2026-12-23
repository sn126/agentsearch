"""Title matches rank well: a search for "invoices" must surface the documents titled "... Invoice ..."
even when contracts mention invoicing all over their text, in every mode and both rerank profiles."""
import uuid

import pytest

from agentsearch import auth
from agentsearch.config import settings
from agentsearch.retrieval import search
from agentsearch.types import SearchRequest

from ._retrieval_seed import purge_tenant_index, seed_connector, seed_doc

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("search_backend")]

PARTIES = ["Northwind Traders", "Contoso Ltd", "Fabrikam Inc", "Tailspin Toys", "Litware Group",
           "Adatum Corp", "Proseware LLC", "Wingtip Partners"]


def _contract(party: str, k: int) -> list[str]:
    return [
        (f"Master Services Agreement between Acme and {party}. Supplier shall invoice Customer monthly in arrears. "
        "Invoices are payable within thirty days of receipt. Disputed invoices must be raised in writing within "
        "ten business days, and undisputed portions of an invoice remain payable."),
        (f"Section {k}.2 Invoicing. Each invoice shall reference the purchase order number and itemise hours. "
        "Late invoices beyond ninety days may be rejected. Customer may audit invoicing records once a year. "
        "Electronic invoicing through the procurement portal is required for all invoices."),
        (f"Section {k}.3 Termination. Either party may terminate for convenience with sixty days notice. Final "
        "invoices for work performed before termination remain due. Confidentiality survives termination."),
    ]


def _bill(party: str, n: int) -> str:
    return (f"Bill to: {party}, 1 Main Street. Number INV-2025-{n:03d}. Date: 2025-0{n}-15. "
            f"Line items: consulting services, {10 * n} hours at $150 per hour. Travel expenses $320. "
            f"Subtotal ${1500 * n + 320}. Sales tax 8%. Total due within 30 days. Pay by bank transfer to account "
            "12-3456. Thank you for your business.")


async def test_titled_invoices_rank_above_contracts_that_mention_invoicing(tenant_factory, monkeypatch):
    a = await tenant_factory("alice@acme.test", [])
    tid = a["tenant_id"]
    try:
        cid = await seed_connector(tid)
        for k, party in enumerate(PARTIES, start=1):
            chunks = _contract(party, k)
            await seed_doc(tid, cid, f"msa{k}", f"Master Services Agreement - {party}", " ".join(chunks),
                           ["public"], chunks=chunks)
        invoices = set()
        for n, party in enumerate(PARTIES[:5], start=1):
            invoices.add(await seed_doc(tid, cid, f"inv{n}", f"Invoice INV-2025-{n:03d} - {party}",
                                        _bill(party, n), ["public"]))
        p = await auth.principal_for_user(uuid.UUID(tid), uuid.UUID(a["user_id"]))
        for profile in ("default", "cpu"):
            monkeypatch.setattr(settings(), "rerank_profile", profile)
            for mode in ("fast", "balanced", "deep"):
                r = await search(p, SearchRequest(objective="invoices", mode=mode, max_results=8))
                top5 = [x.doc_id for x in r.results[:5]]
                hits = len(invoices & set(top5))
                assert hits >= 4, (profile, mode, [x.title for x in r.results])
    finally:
        await purge_tenant_index(tid)
