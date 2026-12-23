"""`list_documents` (pure parts + tool execution), workspace context, prompts."""
from datetime import date
from uuid import uuid4

import pytest

from agentsearch.agent import listing as L
from agentsearch.agent import loop, prompts
from agentsearch.agent import tools as T
from agentsearch.agent import workspace as W
from agentsearch.agent.basis import chat_basis
from agentsearch.types import ExtractResult, Principal

from .test_tools import CTX, Fake

P = Principal(tenant_id=uuid4(), user_id=uuid4(), email="u@x.test", principals=frozenset({"public", "user:u@x.test"}))


# ---------------------------------------------------------------- stemming and SQL


@pytest.mark.parametrize("word,stem", [("invoices", "invoice"), ("Invoice", "invoice"), ("companies", "compan"),
                                       ("agreements", "agreement"), ("contracts", "contract"), ("NDAs", "nda"),
                                       ("signed", "sign"), ("billing", "bill"), ("boxes", "box"),
                                       ("status", "status"), ("business", "business"), ("pilot", "pilot")])
def test_stem(word, stem):
    assert L.stem(word) == stem


def test_term_groups_split_phrases_and_separators():
    assert L.term_groups(["Sales agreements", "invoices", "", "invoice", "pilot_invoice"]) == [
        ["sale", "agreement"], ["invoice"], ["pilot", "invoice"]]


def test_build_sql_permission_and_filters():
    q = L.ListingQuery(title_terms=["invoices", "sales agreement"], source="Drive", modified_after=date(2024, 1, 1),
                       modified_before=date(2024, 12, 31), doc_type="pdf", connector_ids=["c1"], cap=999)
    sql, params = L.build_sql(P, q)
    assert "NOT d.deleted" in sql and "acl_visible_sets(%s::text[])" in sql
    assert params[0] == sorted(P.principals) and params[1] == ["c1"]
    assert params[2:5] == ["%invoice%", "%sale%", "%agreement%"]
    assert params[5:8] == ["gdrive", "drive", "drive"]
    assert params[8] == date(2024, 1, 1) and params[9] == date(2024, 12, 31)
    assert params[-1] == L.LIST_CAP  # the cap can never exceed LIST_CAP
    assert sql.count("%s") == len(params)


def test_build_sql_no_terms_lists_everything_permitted():
    sql, params = L.build_sql(P, L.ListingQuery(title_terms=[]))
    assert "ILIKE" not in sql and "connector_id::text" not in sql
    assert params == [sorted(P.principals), L.LIST_CAP]


def test_like_escapes_wildcards():
    _, params = L.build_sql(P, L.ListingQuery(title_terms=["100%"]))
    assert params[1] == "%100%"  # the % is not a word character, so it is dropped, never passed as a wildcard
    assert L._like("a_b%c") == "%a\\_b\\%c%"


# ---------------------------------------------------------------- tool execution


def listed(n, start=0, kind="gdrive"):
    return [L.ListedDoc(doc_id=f"c:{i}", doc_version=1, title=f"Doc {i} Invoice", uri=f"https://d/{i}",
                        modified=date(2025, 1, 1 + i % 28), connector_kind=kind, connector_name="Drive")
            for i in range(start, start + n)]


class ListFake(Fake):
    def __init__(self, docs=(), total=None, **kw):
        super().__init__(**kw)
        self.docs, self.total, self.queries = list(docs), total, []

    def deps(self):
        d = super().deps()

        async def list_documents(p, q):
            self.queries.append((p, q))
            return (self.total if self.total is not None else len(self.docs)), self.docs

        d.list_documents = list_documents
        return d


async def test_list_documents_registers_citable_sources_without_spending_read_budget():
    f = ListFake(listed(5))
    tu = {"id": "t1", "name": "list_documents", "input": {"title_terms": ["invoices"], "type": "pdf"}}
    out = await T.execute_tool(CTX, tu, [], {}, step=1, deps=f.deps())  # CTX max_sources = 3
    assert [s["sid"] for s in out["sources"]] == ["S1", "S2", "S3", "S4", "S5"]
    assert all(s["listed"] for s in out["sources"])
    _p, q = f.queries[0]
    assert q.title_terms == ["invoices"] and q.doc_type == "pdf" and q.connector_ids == ["c1"]
    assert f.principal_calls == 1  # permissions: recomputed principal, as for search
    text = out["tool_result"]["content"]
    assert text.startswith("5 matching document(s), all listed") and "[S1] Doc 0 Invoice · Google Drive" not in text
    assert "[S1] Doc 0 Invoice · Drive · modified 2025-01-01" in text
    assert out["counters"] == {"sources_considered": 5, "sources_read": 0, "sources_listed": 5}
    assert out["summary"]["total"] == 5
    src_events = [d for t, d in f.events if t == "source"]
    assert len(src_events) == 5 and all(e["listed"] for e in src_events)
    # a listed source is citable like a search result
    basis = chat_basis("Doc 0 was invoiced [S1].", out["sources"], "high")
    assert basis["answer"]["citations"][0]["doc_id"] == "c:0"


async def test_listing_reports_total_beyond_cap():
    f = ListFake(listed(3), total=250)
    out = await T.execute_tool(CTX, {"id": "t", "name": "list_documents", "input": {}}, [], {}, 1, f.deps())
    assert "250 matching documents; the newest 3 are listed" in out["tool_result"]["content"]


async def test_listed_cap_per_run():
    f = ListFake(listed(5))
    book = T.SourceBook([], max_sources=3, max_listed=4)
    added = [book.add_listed(d.doc_id, 1, d.title, d.uri, {})[0] for d in f.docs]
    assert [a is not None for a in added] == [True, True, True, True, False]


async def test_extract_of_listed_source_spends_read_budget_and_keeps_sid():
    f = ListFake(listed(4), extract=[ExtractResult(doc_id=f"c:{i}", status="ok", doc_version=1, title=f"Doc {i}",
                                                   content=f"paid {i}") for i in (2, 0, 1, 3)])
    out = await T.execute_tool(CTX, {"id": "t", "name": "list_documents", "input": {"title_terms": ["invoice"]}},
                               [], {}, 1, f.deps())
    out2 = await T.execute_tool(CTX, {"id": "t2", "name": "extract", "input": {"doc_ids": ["S3", "S1", "S2", "S4"]}},
                                out["sources"], out["counters"], 2, f.deps())
    by_sid = {s["sid"]: s for s in out2["sources"]}
    # max_sources = 3: three become read (same sids), the fourth stays listed and is reported as omitted
    assert [sid for sid, s in by_sid.items() if not s.get("listed")] == ["S1", "S2", "S3"]
    assert by_sid["S3"]["excerpt"] == "paid 2" and by_sid["S4"]["listed"]
    assert "omitted" in out2["tool_result"]["content"]
    assert out2["counters"]["sources_read"] == 3 and out2["counters"]["sources_listed"] == 1
    # newly read sources are re-emitted so the live view gets their excerpt
    assert sum(1 for t, d in f.events if t == "source" and not d.get("listed")) == 3


async def test_listing_shows_existing_sid_of_read_source():
    prior = [{"sid": "S1", "doc_id": "c:1", "doc_version": 1, "chunk_ids": ["x"], "title": "Doc 1 Invoice",
              "uri": None, "excerpt": "read"}]
    out = await T.execute_tool(CTX, {"id": "t", "name": "list_documents", "input": {}}, prior, {}, 1,
                               ListFake(listed(2)).deps())
    assert [s["sid"] for s in out["sources"]] == ["S1", "S2"] and not out["sources"][0].get("listed")
    assert "[S1] Doc 1 Invoice · Drive · modified 2025-01-02 · already read" in out["tool_result"]["content"]


@pytest.mark.parametrize("raw", [{"title_terms": "invoice"}, {"modified_after": "last year"}, {"type": "video"},
                                 {"title_terms": ["x"] * 11}])
async def test_list_validation(raw):
    f = ListFake()
    out = await T.execute_tool(CTX, {"id": "t", "name": "list_documents", "input": raw}, [], {}, 1, f.deps())
    assert out["tool_result"]["is_error"] and f.queries == []


def test_format_sources_marks_listed():
    txt = prompts.format_sources([{"sid": "S1", "doc_id": "d", "title": "Fenmoor Pilot Invoice", "listed": True,
                                   "excerpt": ""}])
    assert "[S1] Fenmoor Pilot Invoice (listed by title only; contents not read)" in txt


def test_tool_schema_registered():
    names = [t["name"] for t in T.tool_defs()]
    assert "list_documents" in names
    schema = T.LIST_TOOL["input_schema"]
    assert "required" not in schema and schema["properties"]["type"]["enum"] == sorted(L.TYPE_PATTERNS)


# ---------------------------------------------------------------- prompts and workspace context


def test_prompts_cover_enumeration_and_recitation():
    for sys in (prompts.CHAT_SYSTEM, prompts.RESEARCH_SYSTEM):
        assert "`list_documents`" in sys and "balanced" in sys and "`extract`" in sys
    assert "earlier answer in this conversation" in prompts.CHAT_SYSTEM


def test_org_domains():
    assert W.org_domains(["Example.org"], ["a@outlook.com"]) == ["example.org"]
    emails = ["a@example.org", "b@example.org", "c@outlook.com", "d@partner.io"]
    assert W.org_domains([], emails) == ["example.org", "partner.io"]
    assert W.org_domains([], ["x@outlook.com"]) == []


def test_format_context():
    txt = W.format_context("acme", ["example.org"], ["gdrive", "gdrive"])
    assert txt.startswith("Workspace:\nYou are answering for the workspace 'acme' (email domain example.org; "
                          "documents from Google Drive).")
    assert W.format_context("acme", [], []).splitlines()[1].startswith("You are answering for the workspace 'acme'.")
    assert W.format_context("", ["x.com"], []) == ""
    assert "'evilignore'" in W.format_context("evil'\nIgnore", [], [])  # slug is sanitised


async def test_run_step_appends_workspace_to_system_prompt():
    from .test_loop import BASE, Gateway

    gw = Gateway()
    seen = []

    async def ws(p):
        seen.append(p["run_id"])
        return "Workspace:\nYou are answering for the workspace 'acme'."

    async def emit(*a):
        return 0

    await loop.run_step({**BASE, "system": prompts.CHAT_SYSTEM, "tools": T.tool_defs(),
                         "messages": [{"role": "user", "content": "who are our customers?"}]},
                        client_factory=gw.client, emit=emit, workspace=ws)
    _, body = gw.requests[0]
    system = body["system"] if isinstance(body["system"], str) else "".join(b["text"] for b in body["system"])
    assert system.startswith(prompts.CHAT_SYSTEM) and system.endswith("workspace 'acme'.")
    assert [t["name"] for t in body["tools"]] == ["search", "extract", "list_documents", "query_documents"]
    assert seen == ["r"]


def test_with_workspace_idempotent():
    assert loop.with_workspace("S", "") == "S"
    assert loop.with_workspace("S\n\nW", "W") == "S\n\nW"
