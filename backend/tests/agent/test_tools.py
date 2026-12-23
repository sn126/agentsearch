"""Tool schemas, source numbering and tool execution with injected dependencies."""
import json
from uuid import uuid4

import pytest

from agentsearch.agent import tools as T
from agentsearch.types import ExtractResult, Principal, SearchResponse, SearchResult

CTX = {"run_id": "r1", "tenant_id": str(uuid4()), "user_id": str(uuid4()), "tier": "base", "max_sources": 3,
       "search_mode": "balanced", "connector_ids": ["c1"]}


def res(doc, v=1, n=1):
    return SearchResult(doc_id=doc, doc_version=v, chunk_ids=[f"{doc}#{v}#{i}" for i in range(n)], title=doc.upper(),
                        uri=f"file://{doc}", excerpt=f"about {doc}", score=1.0)


class Fake:
    def __init__(self, results=(), extract=()):
        self.results, self.extract_results = list(results), list(extract)
        self.events, self.rows, self.requests, self.principal_calls = [], [], [], 0

    def deps(self):
        async def search(p, req):
            self.requests.append(req)
            return SearchResponse(results=self.results, mode=req.mode, index_generation="as_chunks_v1")

        async def extract(p, req):
            self.requests.append(req)
            return self.extract_results

        async def principal(tid, uid):
            self.principal_calls += 1
            return Principal(tenant_id=tid, user_id=uid, email="u@x", principals=frozenset({"public"}))

        async def emit(run_id, t, d):
            self.events.append((t, d))
            return len(self.events)

        async def record(tid, run_id, rows, role):
            self.rows.extend((r, role) for r in rows)

        return T.ToolDeps(search=search, extract=extract, principal=principal, emit=emit, record=record)


def test_tool_defs():
    defs = T.tool_defs()
    assert [d["name"] for d in defs] == ["search", "extract", "list_documents", "query_documents"]
    assert all(d["eager_input_streaming"] for d in defs)
    assert "eager_input_streaming" not in T.tool_defs(False)[0]
    assert T.SEARCH_TOOL["input_schema"]["required"] == ["objective"]


def test_source_book_numbering_is_stable():
    b = T.SourceBook([], max_sources=2)
    s1, new1 = b.add("d1", 1, ["d1#1#0"], "D1", None, "x")
    s2, _ = b.add("d2", 1, ["d2#1#0"], "D2", None, "y")
    again, new_again = b.add("d1", 1, ["d1#1#3"], "D1", None, "longer excerpt")
    capped, _ = b.add("d3", 1, [], "D3", None, "z")
    assert (s1["sid"], s2["sid"], again["sid"]) == ("S1", "S2", "S1") and new1 and not new_again
    assert again["chunk_ids"] == ["d1#1#0", "d1#1#3"] and capped is None
    assert b.resolve("S2") == "d2" and b.resolve("[s1]") == "d1" and b.resolve("d9") == "d9"
    b2 = T.SourceBook(b.sources, max_sources=5)  # survives a round trip through workflow state
    assert b2.add("d3", 1, [], "D3", None, "z")[0]["sid"] == "S3"


async def test_search_executes_as_principal_records_and_numbers():
    f = Fake([res("a", n=2), res("b"), res("c"), res("d")])
    tu = {"id": "tu1", "name": "search", "input": {"objective": "what", "queries": ["k"]}}
    prior = [{"sid": "S1", "doc_id": "b", "doc_version": 1, "chunk_ids": ["b#1#0"], "title": "B", "uri": None,
              "excerpt": "old"}]
    out = await T.execute_tool(CTX, tu, prior, {}, step=2, deps=f.deps())
    sids = [s["sid"] for s in out["sources"]]
    assert sids == ["S1", "S2", "S3"]  # b keeps S1, a -> S2, c -> S3, d omitted (max_sources=3)
    assert [s["doc_id"] for s in out["sources"]] == ["b", "a", "c"]
    assert f.principal_calls == 1 and f.requests[0].connector_ids == ["c1"] and f.requests[0].mode == "balanced"
    assert out["tool_result"]["tool_use_id"] == "tu1" and "[S2] A" in out["tool_result"]["content"]
    assert "omitted" in out["tool_result"]["content"]
    assert {r[0][0] for r in f.rows} == {"a#1#0", "a#1#1", "b#1#0", "c#1#0"} and {r[1] for r in f.rows} == {"candidate"}
    types = [e[0] for e in f.events]
    assert types[0] == "tool_call" and types.count("source") == 2 and types[-2:] == ["tool_result", "progress"]
    assert f.events[-1][1] == {"sources_considered": 4, "sources_read": 3, "sources_listed": 0, "step": 2}
    assert out["index_generation"] == "as_chunks_v1"


async def test_invalid_input_returns_error_result():
    f = Fake()
    out = await T.execute_tool(CTX, {"id": "t", "name": "search", "input": {"queries": "x"}}, [], {}, 1, f.deps())
    assert out["tool_result"]["is_error"] and "INVALID_JSON" in out["tool_result"]["content"]
    assert f.requests == [] and f.principal_calls == 0
    # the model is told what is wrong, not only handed its input back (Sonnet repeated a 25-id extract call)
    out = await T.execute_tool(CTX, {"id": "t", "name": "extract", "input": {"doc_ids": [f"S{i}" for i in range(25)]}},
                               [], {}, 1, f.deps())
    body = json.loads(out["tool_result"]["content"])
    assert body["errors"] and body["errors"][0].startswith("doc_ids:") and "20" in body["errors"][0]
    out = await T.execute_tool(CTX, {"id": "t", "name": "nope", "input": {}}, [], {}, 1, f.deps())
    assert out["tool_result"]["is_error"]


async def test_extract_resolves_sids():
    f = Fake(extract=[ExtractResult(doc_id="a", status="ok", doc_version=1, title="A", content="full text"),
                      ExtractResult(doc_id="zz", status="not_found")])
    prior = [{"sid": "S1", "doc_id": "a", "doc_version": 1, "chunk_ids": [], "title": "A", "uri": None, "excerpt": "e"}]
    out = await T.execute_tool(CTX, {"id": "t", "name": "extract", "input": {"doc_ids": ["S1", "zz"]}}, prior, {}, 1,
                               f.deps())
    assert f.requests[0].doc_ids == ["a", "zz"]
    assert "[S1] A" in out["tool_result"]["content"] and "full text" in out["tool_result"]["content"]
    assert "zz" in out["tool_result"]["content"]
    assert [s["sid"] for s in out["sources"]] == ["S1"]


@pytest.mark.parametrize("raw", [None, "str", {"doc_ids": []}])
async def test_extract_validation(raw):
    out = await T.execute_tool(CTX, {"id": "t", "name": "extract", "input": raw}, [], {}, 1, Fake().deps())
    assert out["tool_result"]["is_error"]
