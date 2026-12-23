"""Basis parsing, wrapper schema, research basis mapping, dotted paths."""
import jsonschema

from agentsearch.agent import basis as B
from agentsearch.llm.schemagen import generate_structured

SOURCES = [
    {"sid": "S1", "doc_id": "c:a", "doc_version": 2, "chunk_ids": ["c:a#2#0", "c:a#2#1"], "title": "A", "uri": None,
     "excerpt": "alpha"},
    {"sid": "S2", "doc_id": "c:b", "doc_version": 1, "chunk_ids": ["c:b#1#0"], "title": "B", "uri": None,
     "excerpt": "beta"},
    {"sid": "S3", "doc_id": "c:c", "doc_version": 1, "chunk_ids": [], "title": "C", "uri": None, "excerpt": "c",
     "dropped": True},
]


def test_parse_markers_forms_and_order():
    t = "x [S2] y [S1, S3] z [S2][s4] [S10;S1] [Sx] S5"
    assert B.parse_markers(t) == ["S2", "S1", "S3", "S4", "S10"]


def test_split_confidence():
    ans, conf = B.split_confidence("Revenue rose [S1].\n\nConfidence: High")
    assert ans == "Revenue rose [S1]." and conf == "high"
    assert B.split_confidence("no line") == ("no line", None)
    ans, conf = B.split_confidence("a\n**Confidence:** low\n")
    assert conf == "low" and ans == "a"


def test_chat_basis_resolves_known_sids_only():
    b = B.chat_basis("See [S2] and [S1] and [S9] and dropped [S3]", SOURCES, None)
    fb = b["answer"]
    assert [c["sid"] for c in fb["citations"]] == ["S2", "S1"]
    assert fb["citations"][1]["chunk_ids"] == ["c:a#2#0", "c:a#2#1"]
    assert fb["confidence"] == "medium" and fb["reasoning"] == ""
    assert B.chat_basis("[S1]", SOURCES, "low")["answer"]["confidence"] == "low"


USER_SCHEMA = {"type": "object", "required": ["name", "tags", "owner"],
               "properties": {"name": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}},
                              "owner": {"type": "object", "properties": {"email": {"type": "string"}},
                                        "required": ["email"]}}}


def test_wrapper_schema_shape_and_fake_output_validates():
    w = B.wrapper_schema(USER_SCHEMA)
    assert w["required"] == ["output", "basis"] and w["additionalProperties"] is False
    assert w["properties"]["output"]["additionalProperties"] is False
    assert w["properties"]["output"]["properties"]["owner"]["additionalProperties"] is False
    assert "additionalProperties" not in USER_SCHEMA  # not mutated
    item = w["properties"]["basis"]["items"]
    assert item["required"] == ["field", "citations", "reasoning", "confidence"]
    jsonschema.Draft202012Validator.check_schema(w)
    jsonschema.validate(generate_structured(w), w)


def test_research_basis_maps_and_merges():
    entries = [
        {"field": "name", "citations": ["S1", "[S2]", "S9"], "reasoning": "r1", "confidence": "high"},
        {"field": "tags.0", "citations": ["S3"], "reasoning": "", "confidence": "low"},
        {"field": "name", "citations": ["S2"], "reasoning": "r2", "confidence": "medium"},
        {"field": "", "citations": ["S1"], "reasoning": "", "confidence": "high"},
    ]
    b = B.research_basis(entries, SOURCES)
    assert set(b) == {"name", "tags.0"}
    assert [c["sid"] for c in b["name"]["citations"]] == ["S1", "S2"]
    assert b["name"]["confidence"] == "medium" and b["name"]["reasoning"] == "r1 r2"
    assert b["tags.0"]["citations"] == []  # S3 was dropped by verification
    rows = B.cited_rows(b)
    assert sorted(rows) == [("c:a#2#0", "c:a", 2), ("c:a#2#1", "c:a", 2), ("c:b#1#0", "c:b", 1)]
    assert B.cited_doc_ids(b) == ["c:a", "c:b"]


def test_paths_and_merge():
    out = {"name": "x", "tags": ["a", "b"], "owner": {"email": "e"}}
    assert B.get_path(out, "tags.1") == "b" and B.get_path(out, "tags.5") is None
    assert B.sub_schema(USER_SCHEMA, "tags.0") == {"type": "string"}
    assert B.sub_schema(USER_SCHEMA, "owner.email") == {"type": "string"}
    assert B.sub_schema(USER_SCHEMA, "nope") is None
    basis = {"owner.email": {"citations": [], "confidence": "low", "reasoning": ""},
             "name": {"citations": [], "confidence": "high", "reasoning": ""}}
    child_b = {"value": {"citations": [{"sid": "S1", "doc_id": "c:z", "doc_version": 1}], "confidence": "high",
                         "reasoning": "found"}}
    assert B.merge_field(out, basis, "owner.email", {"value": "new@x"}, child_b)
    assert out["owner"]["email"] == "new@x" and basis["owner.email"]["confidence"] == "high"
    assert basis["name"]["confidence"] == "high"
    assert not B.merge_field(out, basis, "owner.email", {}, {})


def test_support_line_and_unsupported_answers_carry_no_citations():
    ans, sup = B.split_support("Nothing here [S1].\n\nSupport: None\n")
    assert sup == "none" and ans == "Nothing here [S1]."
    assert B.split_support("plain") == ("plain", None)
    # the model says no source supports the answer
    assert B.is_unsupported("x [S1]", "medium", "none") and not B.is_unsupported("x [S1]", "low", "full")
    # failing that, a short low-confidence "found nothing" answer counts
    assert B.is_unsupported("I could not find anything about that in the documents [S1].", "low", None)
    assert B.is_unsupported("The documents do not mention this [S1][S2].", "low", None)
    assert not B.is_unsupported("I could not find anything about that [S1].", "high", None)
    assert not B.is_unsupported("Revenue was 12M in Q3 [S1].", "low", None)
    assert not B.is_unsupported("The roadmap lists three themes [S1]. " + "More detail. " * 60 +
                                "No information on pricing.", "low", None)
    stripped = B.strip_markers("I could not find anything [S1] about that [S2][S3].")
    assert stripped == "I could not find anything about that." and not B.parse_markers(stripped)
    assert B.chat_basis(stripped, SOURCES, "low")["answer"]["citations"] == []
