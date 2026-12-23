"""Read-time redaction, strict and lenient."""
from uuid import uuid4

from agentsearch.agent import redaction
from agentsearch.types import Principal


def _cit(doc, sid="S1"):
    return {"sid": sid, "doc_id": doc, "doc_version": 1, "chunk_ids": [], "excerpt": f"text of {doc}"}


OUTPUT = {"answer": "x", "facts": {"a": "secret-a", "b": "mixed"}, "list": ["p", "q"]}
BASIS = {
    "facts.a": {"citations": [_cit("d1")], "reasoning": "from d1", "confidence": "high"},
    "facts.b": {"citations": [_cit("d1"), _cit("d2", "S2")], "reasoning": "both", "confidence": "medium"},
    "list.1": {"citations": [_cit("d2", "S2")], "reasoning": "d2", "confidence": "low"},
    "answer": {"citations": [], "reasoning": "", "confidence": "medium"},
}


def test_strict_redacts_any_unreadable():
    out, b, rep = redaction.apply_redaction(OUTPUT, BASIS, readable={"d2"})
    assert rep["redacted_fields"] == ["facts.a", "facts.b"] and rep["policy"] == "strict"
    assert out["facts"]["a"] == {"redacted": True, "reason": "access_changed"}
    assert out["facts"]["b"] == {"redacted": True, "reason": "access_changed"}
    assert out["list"] == ["p", "q"] and out["answer"] == "x"
    # unreadable excerpts never returned; readable ones kept
    assert b["facts.b"]["citations"][0]["excerpt"] is None
    assert b["facts.b"]["citations"][1]["excerpt"] == "text of d2"
    assert b["facts.a"]["reasoning"] == "" and b["facts.a"]["redacted"] is True
    assert OUTPUT["facts"]["a"] == "secret-a"  # input untouched


def test_lenient_redacts_only_when_none_readable():
    out, b, rep = redaction.apply_redaction(OUTPUT, BASIS, readable={"d2"}, policy="lenient")
    assert rep["redacted_fields"] == ["facts.a"]
    assert out["facts"]["b"] == "mixed"
    assert b["facts.b"]["citations"][0]["excerpt"] is None  # still stripped


def test_list_element_and_all_readable():
    out, _b, rep = redaction.apply_redaction(OUTPUT, BASIS, readable={"d1"})
    assert rep["redacted_fields"] == ["facts.b", "list.1"] and out["list"][1]["redacted"] is True
    out, b, rep = redaction.apply_redaction(OUTPUT, BASIS, readable={"d1", "d2"})
    assert rep["redacted_fields"] == [] and out == OUTPUT and b == BASIS


def test_none_output_and_basis():
    assert redaction.apply_redaction(None, None, set()) == (None, None, {
        "policy": "strict", "redacted_fields": [], "unreadable_citations": 0})


async def test_redact_uses_readable_docs(monkeypatch):
    seen = {}

    async def fake_readable(conn, p, ids):
        seen["ids"] = list(ids)
        return {"d2": 1}

    monkeypatch.setattr(redaction.acl, "readable_docs", fake_readable)
    p = Principal(tenant_id=uuid4(), user_id=uuid4(), email="u@x", principals=frozenset({"public"}))
    _out, _b, rep = await redaction.redact(None, p, OUTPUT, BASIS)
    assert seen["ids"] == ["d1", "d2"] and rep["redacted_fields"] == ["facts.a", "facts.b"]
