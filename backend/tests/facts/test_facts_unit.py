"""Fact layer without a database: normalisation, verification, rules extraction on real corpus documents, entity
resolution, aggregation, the count-equals-citations gate, and the query_documents tool with injected deps."""
import json
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from agentsearch.agent import tools as T
from agentsearch.evals import facts as E
from agentsearch.facts import consistency as C
from agentsearch.facts import normalize as N
from agentsearch.facts import query as Q
from agentsearch.facts import resolve, rules, schemas, verify
from agentsearch.facts.pipeline import DocInput, merge, process
from agentsearch.facts.schemas import FieldValue
from agentsearch.facts.store import purge_tables, to_rows
from agentsearch.llm.providers import FakeProvider
from agentsearch.types import Principal

TRUTH, GOLD, QS = E.load()
DOCS = {d["path"]: d for d in TRUTH["docs"]}


def doc(path_part: str) -> dict:
    return next(d for p, d in DOCS.items() if path_part in p)


# ---------------------------------------------------------------- normalize / verify

def test_quote_key_absorbs_wrapping_and_dehyphenation():
    text = "Signed for Tallowmere by Dana Okonkwo-\nReyes, on\n2023-11-02."
    loc = N.Located(text)
    assert loc.find("Dana Okonkwo-Reyes, on 2023-11-02") is not None
    assert loc.find("Dana Okonkwo Reyes, on 2024-11-02") is None


@pytest.mark.parametrize("s,want", [
    ("USD 18,000.00", (Decimal("18000.00"), "USD")), ("$1.2 million", (Decimal("1200000.00"), "USD")),
    ("EUR 950", (Decimal("950.00"), "EUR"))])
def test_money(s, want):
    assert N.money_in(s)[0] == want


def test_dates_and_durations():
    assert date(2023, 11, 2) in N.dates_in("Effective 2 November 2023")
    assert 24 in N.months_in("two (2) years from the effective date")
    assert 45 in N.net_days_in("Payment terms: Net 45 days")


def test_verify_rejects_value_not_in_quote_and_role_words_as_signer():
    loc = N.Located("Pilot duration: 90 days from kickoff.")
    fv = FieldValue("term_months", "int", 3, "Pilot duration: 90 days from kickoff.", "llm:x")
    verify.check(fv, "contract", loc)
    assert fv.verified is False
    good = FieldValue("term_months", "int", 3, "Pilot duration: 3 months.", "llm:x")
    verify.check(good, "contract", N.Located("Pilot duration: 3 months."))
    assert good.verified and good.reason == ""
    assert not verify.looks_like_person("its authorised signatory")
    assert verify.looks_like_person("Dana Okonkwo-Reyes")


def test_fabricated_quote_is_unverified():
    fv = FieldValue("amount", "money", (Decimal("5000"), "USD"), "Amount due: USD 5,000.00", "llm:x")
    verify.check(fv, "invoice", N.Located("Amount due: USD 4,000.00"))
    assert not fv.verified and fv.reason == "quote_not_found"


# ---------------------------------------------------------------- rules tier on real corpus documents (L5)

def test_classify_real_documents():
    assert rules.classify(doc("inv_2023_0088_ipg")["title"], doc("inv_2023_0088_ipg")["text"]).doc_type == "invoice"
    nda = doc("NDA - Brackenfield")
    assert rules.classify(nda["title"], nda["text"]).doc_type == "contract"


async def test_rules_extract_signed_nda_with_provenance():
    d = doc("NDA - Brackenfield")
    r = await process(DocInput(d["path"], 3, d["title"], d["text"], d["path"]))
    by = {f.field: f for f in r.facts if f.field not in ("party", "signature")}
    assert r.status == "ok" and r.doc_type == "contract" and r.extractor == "rules"
    assert by["contract_kind"].value == "nda" and by["status"].value == "signed"
    assert all(f.verified for f in r.facts)
    for f in r.facts:  # every fact's quote occurs in the text at its span
        assert f.quote and f.span and N.key(d["text"][f.span[0]:f.span[1]]) == N.key(f.quote)
    rows = to_rows(r.facts)
    assert all(row["quote"] and row["extractor"] == "rules" for row in rows)


async def test_draft_is_not_signed():
    d = doc("BHS_MSA_draft_v1")
    r = await process(DocInput(d["path"], 1, d["title"], d["text"], d["path"]))
    st = [f for f in r.facts if f.field == "status"]
    assert st and st[0].value == "draft"
    assert not any(f.field == "signature" and f.verified for f in r.facts)


async def test_fake_llm_values_never_verified_rules_values_kept():
    from agentsearch.facts.llm import ProviderLLM
    d = doc("NDA - Brackenfield")
    r = await process(DocInput(d["path"], 1, d["title"], d["text"], d["path"]),
                      llm=ProviderLLM("fake-model", FakeProvider()))
    llm_only = [f for f in r.facts if f.extractor.startswith("llm:") and "+rules" not in f.extractor]
    assert all(not f.verified for f in llm_only)
    assert any(f.verified and f.field == "contract_kind" for f in r.facts)


def test_merge_disagreement_is_flagged():
    a = FieldValue("amount", "money", (Decimal("10"), "USD"), "q", "llm:m@p1", verified=True)
    b = FieldValue("amount", "money", (Decimal("12"), "USD"), "q2", "rules", verified=True)
    out = merge("invoice", [b], [a])
    m = next(f for f in out if f.field == "amount")
    assert m.extra.get("disputed") and m.confidence < 0.9


# ---------------------------------------------------------------- entity resolution (c04 class)

def test_acronym_and_variants_cluster():
    assert resolve.rule_match("IPG", "Ivybridge Pharmacy Group")
    assert resolve.rule_match("Ivybridge Pharmacy Group, Inc.", "Ivybridge Pharmacy Group")
    assert not resolve.rule_match("Brackenfield Health Systems", "Northcastle Health")
    cl = resolve.clusters(["IPG", "Ivybridge Pharmacy Group", "Brackenfield Health Systems, Inc.", "BHS"])
    assert cl["IPG"] == cl["Ivybridge Pharmacy Group"] != cl["Brackenfield Health Systems, Inc."]


# ---------------------------------------------------------------- aggregation over the real corpus (T0)

@pytest.fixture(scope="module")
async def extracted():
    return await E.extract_all(TRUTH, concurrency=8)


async def test_t0_meets_the_gate(extracted):
    fields = E.score_fields(GOLD, extracted, [TRUTH["domain"]])
    for t, c in fields["by_type"].items():
        assert (c["precision"] or 1.0) >= E.GATE_PRECISION, t
    enum = E.score_enumeration(GOLD, TRUTH, QS, extracted, [TRUTH["domain"]])
    assert enum["enumeration_f1"] >= 0.95
    for qid, v in enum["per_question"].items():
        assert v["benchmark"]["count_check"] in (True, None), qid


async def test_alias_bridges_acronym_titled_invoices(extracted):
    rows = E._rows_for(extracted, "invoice")
    q = Q.QueryInput(doc_type="invoice", filters=[Q.Filter(field="customer", op="eq", value="IPG")],
                     aggregate="sum", field="amount")
    res = Q.run(q, rows, {}, None, [TRUTH["domain"]])
    q2 = q.model_copy(update={"filters": [Q.Filter(field="customer", op="eq", value="Ivybridge Pharmacy Group")]})
    res2 = Q.run(q2, rows, {}, None, [TRUTH["domain"]])
    assert res.total == res2.total > 0 and res.agg["sum"] == res2.agg["sum"]


def test_unknown_field_is_a_model_readable_error():
    probs = Q.validate_request(Q.QueryInput(doc_type="invoice", filters=[Q.Filter(field="colour", op="eq",
                                                                                        value="x")]))
    assert probs and "colour" in probs[0]


# ---------------------------------------------------------------- the count gate

def _vrow(doc_id, field, kind, text=None, num=None, cur=None, d=None, verified=True):
    return {"doc_id": doc_id, "doc_version": 1, "title": doc_id, "uri": None, "field": field, "kind": kind,
            "ordinal": 0, "value_text": text, "value_num": num, "value_date": d, "currency": cur, "qualifier": None,
            "quote": f"{field} {text or num}", "verified": verified, "extractor": "rules", "confidence": 1.0,
            "extra": {}}


def _invoices(n=3, with_unverified=True):
    rows = []
    for i in range(n):
        did = f"inv{i}"
        rows += [_vrow(did, "invoice_number", "id", f"INV-{i:04d}"), _vrow(did, "status", "enum", "overdue"),
                 _vrow(did, "amount", "money", f"USD {100 * (i + 1)}.00", Decimal(100 * (i + 1)), "USD")]
    if with_unverified:  # a fourth invoice whose amount failed verification: never counted in the sum
        rows += [_vrow("invX", "invoice_number", "id", "INV-9999"), _vrow("invX", "status", "enum", "overdue"),
                 _vrow("invX", "amount", "money", "USD 999.00", Decimal(999), "USD", verified=False)]
    return rows


def test_ledger_passes_when_every_record_is_cited_and_fails_otherwise():
    q = Q.QueryInput(doc_type="invoice", filters=[Q.Filter(field="status", op="eq", value="overdue")],
                     aggregate="sum", field="amount")
    res = Q.run(q, _invoices(), {}, None, None)
    assert res.total == 4 and res.agg["sum"] == {"USD": Decimal(600)}  # invX counted, its unverified amount not
    full = {d.doc_id: f"S{i + 1}" for i, r in enumerate(res.records) for d in r.docs}
    lg = C.ledger(res, full)
    assert lg["ok"] and lg["count"] == lg["cited_records"] == 4 and Decimal(lg["cited_value"]["USD"]) == 600
    partial = dict(list(full.items())[:2])
    bad = C.ledger(res, partial)
    assert not bad["ok"] and "count 4" in bad["problems"][0]
    assert "CHECK FAILED" in C.gate_text(bad)


def test_answer_check_catches_count_vs_list_mismatch_and_wrong_total():
    lg = {"qid": "q1", "doc_type": "invoice", "aggregate": "list", "group_by": None, "count": 3,
          "cited_records": 3, "record_sids": [["S1"], ["S2"], ["S3"]], "value": {"USD": "600"}, "ok": True}
    good = "There are 3 overdue invoices: INV-0000 [S1], INV-0001 [S2] and INV-0002 [S3], USD 600.00 in total."
    assert C.check_answer(good, [lg]) == []
    short = "There are three overdue invoices: INV-0000 [S1] and INV-0001 [S2]."
    iss = C.check_answer(short, [lg])
    assert iss[0]["issue"] == "count_list_mismatch" and iss[0]["missing"] == ["S3"]
    wrong_total = "3 overdue invoices [S1] [S2] [S3] total USD 601.00."
    assert C.check_answer(wrong_total, [lg])[0]["issue"] == "total_mismatch"
    assert C.check_answer("Nothing relevant.", [lg]) == []  # cites none of the query's records


def test_finalize_count_check_appends_note():
    from agentsearch.workflows.activities import _count_check
    lg = {"qid": "q1", "doc_type": "contract", "aggregate": "list", "group_by": None, "count": 2,
          "cited_records": 2, "record_sids": [["S1"], ["S2"]], "ok": True}
    sources = [{"sid": "S1", "doc_id": "a", "fact_ledgers": [lg]}, {"sid": "S2", "doc_id": "b"}]
    cc = _count_check("We have 2 signed NDAs: Acme [S1].", sources)
    assert cc["ok"] is False and cc["issues"][0]["missing"] == ["S2"]
    assert _count_check("We have 2 signed NDAs: Acme [S1] and Beta [S2].", sources)["ok"] is True
    assert _count_check("x [S1]", [{"sid": "S1", "doc_id": "a"}]) is None


# ---------------------------------------------------------------- the tool

CTX = {"run_id": "r1", "tenant_id": str(uuid4()), "user_id": str(uuid4()), "tier": "base", "max_sources": 3,
       "search_mode": "balanced", "connector_ids": ["c1"]}


class Fake:
    def __init__(self, rows):
        self.rows, self.events, self.queries = rows, [], []

    def deps(self):
        async def query_documents(p, q, connector_ids=None):
            self.queries.append(q)
            return Q.run(q, self.rows, {"visible": 10, "typed": 4, "extracted": 4}, None, None)

        async def principal(tid, uid):
            return Principal(tenant_id=tid, user_id=uid, email="u@x", principals=frozenset({"public"}))

        async def emit(run_id, t, d):
            self.events.append((t, d))
            return len(self.events)

        async def record(*a):
            return None

        return T.ToolDeps(query_documents=query_documents, principal=principal, emit=emit, record=record)


async def test_query_tool_cites_every_record_and_carries_the_ledger():
    f = Fake(_invoices())
    tu = {"id": "t", "name": "query_documents",
          "input": {"doc_type": "invoice", "filters": [{"field": "status", "op": "eq", "value": "overdue"}],
                    "aggregate": "count", "include_unverified": True}}
    out = await T.execute_tool(CTX, tu, [], {"sources_considered": 0, "sources_read": 0}, 1, f.deps())
    text = out["tool_result"]["content"]
    assert "COUNT: 4" in text and "Records behind the count: [S1] [S2] [S3] [S4]" in text
    assert "Check: the count (4) equals the 4 cited record(s)" in text
    assert f.queries[0].include_unverified is False  # the model cannot opt into unverified values
    srcs = out["sources"]
    assert len(srcs) == 4 and all(s["listed"] and s["facts"] for s in srcs)  # no read budget spent (max 3)
    assert C.collect(srcs)[0]["count"] == 4
    assert "Quotes:" in srcs[0]["excerpt"]


async def test_query_tool_tells_lite_to_finish_from_a_passing_result():
    from agentsearch.agent.prompts import query_done_hint
    tu = {"id": "t", "name": "query_documents", "input": {"doc_type": "invoice", "aggregate": "count"}}
    for tier, want in (("lite", True), ("base", False)):
        out = await T.execute_tool({**CTX, "tier": tier}, tu, [], {"sources_considered": 0, "sources_read": 0}, 1,
                                   Fake(_invoices()).deps())
        assert (query_done_hint("lite") in out["tool_result"]["content"]) is want


async def test_query_tool_gate_fails_when_listed_cap_is_reached():
    f = Fake(_invoices())
    tu = {"id": "t", "name": "query_documents", "input": {"doc_type": "invoice"}}
    prior = [{"sid": f"S{i + 1}", "doc_id": f"other{i}", "doc_version": 1, "chunk_ids": [], "title": "x",
              "uri": None, "excerpt": "", "listed": True} for i in range(T.MAX_LISTED - 2)]  # 2 listed slots left
    out = await T.execute_tool(CTX, tu, prior, {"sources_considered": 0, "sources_read": 0}, 1, f.deps())
    assert "CHECK FAILED" in out["tool_result"]["content"]
    assert [d for t, d in f.events if t == "tool_result"][0]["count_check"] is False


async def test_query_tool_rejects_bad_requests_readably():
    f = Fake([])
    tu = {"id": "t", "name": "query_documents",
          "input": {"doc_type": "invoice", "filters": [{"field": "nope", "op": "eq", "value": 1}]}}
    out = await T.execute_tool(CTX, tu, [], {"sources_considered": 0, "sources_read": 0}, 1, f.deps())
    assert out["tool_result"].get("is_error") and "nope" in json.dumps(out["tool_result"]["content"])


def test_tool_schema_and_purge_registry():
    names = [t["name"] for t in T.tool_defs()]
    assert names[-1] == "query_documents"
    assert set(T.QUERY_TOOL["input_schema"]["properties"]["doc_type"]["enum"]) == set(Q.QUERY_TYPES)
    assert ("fact", "doc_id") in purge_tables() and ("doc_card", "doc_id") in purge_tables()
    assert schemas.pipeline_key("rules") != schemas.pipeline_key("rules+gliner")


def test_final_calls_see_the_query_results():
    """The research final call sees sources, not tool results: the exact count must travel with the sources."""
    from agentsearch.agent import prompts
    lg = {"qid": "q", "doc_type": "purchase_order", "filters": [{"field": "po_date", "op": "eq", "value": "2025"}],
          "aggregate": "sum", "field": "total", "group_by": None, "count": 2, "record_sids": [["S1"], ["S2"]],
          "value": {"USD": "13710.50"}, "groups": [], "ok": True}
    src = [{"sid": "S1", "doc_id": "a", "title": "PO-1", "fact_ledgers": [lg]}, {"sid": "S2", "doc_id": "b",
                                                                              "title": "PO-2"}]
    msg = prompts.final_research_message("task", {"type": "object"}, src)
    assert "purchase_order where po_date eq '2025': COUNT 2, sum of total USD 13710.50; records: [S1] [S2]" in msg
    assert "COUNT 2" in prompts.final_chat_message("how many?", src)
    assert "Query results" not in prompts.final_chat_message("q", [{"sid": "S1", "doc_id": "a", "title": "x"}])


def test_extraction_schemas_never_put_an_enum_under_a_type_list():
    """Claude structured outputs reject {"type": [...], "enum": [...]} with a 400; nullable enums use anyOf."""
    def walk(node):
        if isinstance(node, dict):
            assert not ("enum" in node and isinstance(node.get("type"), list)), node
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    for t in schemas.SCHEMAS:
        walk(schemas.json_schema(t))
    walk(schemas.CLASSIFY_SCHEMA)


def test_status_derived_from_a_dated_signature_but_not_in_drafts():
    from agentsearch.facts.pipeline import derive_status
    q = "For Acme Inc.: Dana Reyes (CEO), signed 2 November 2023."
    sig = FieldValue("signature", "person", "Dana Reyes", q, "llm:m@p1", qualifier="Acme Inc.",
                     extra={"date": "2023-11-02"}, verified=True)
    out = derive_status("contract", [sig], N.Located("Mutual NDA\n" + q))
    st = [f for f in out if f.field == "status"]
    assert st and st[0].value == "signed" and st[0].verified and st[0].extractor == "derived:signature"
    assert not [f for f in derive_status("contract", [sig], N.Located("DRAFT v2\n" + q)) if f.field == "status"]


@pytest.mark.parametrize("body,want", [
    ("Renewal date: 2027-08-15\nAuto-renewal: Yes\n", ("2027-08-15", "yes")),
    ("Renewal date: 2027-09-01\nAuto-renewal: No\n", ("2027-09-01", "no")),
    ("12.2 This Agreement renews automatically on 1 July 2027 unless notice is given.\n", (None, "yes")),
    ("12.2 This Agreement does not renew. It expires on 2027-08-01.\n", (None, "no")),
])
async def test_contract_renewal_rules(body, want):
    text = ("Hosting Services Agreement\n\nThis Agreement is entered into on 2025-08-15 between Acme Ltd (the "
            "\"Customer\") and Example Hosting LLC (the \"Supplier\").\n\n" + body)
    r = await process(DocInput("d1", 1, "Hosting Services Agreement", text))
    got = {f.field: f.value for f in r.facts if f.verified}
    assert (got.get("renewal_date"), got.get("auto_renew")) == want
