"""Pure helpers of the Postgres chunk index's lexical lists (index/pg.py)."""
from agentsearch.index import pg
from agentsearch.index.base import title_terms_needed


def test_title_terms_needed_matches_opensearch_2_lt_75():
    assert [title_terms_needed(n) for n in range(1, 9)] == [1, 2, 2, 3, 3, 4, 5, 6]


def test_at_least_builds_or_of_ands():
    assert pg._at_least(["a", "b", "c"], 1) == "'a' | 'b' | 'c'"
    assert pg._at_least(["a", "b", "c"], 2) == "('a' & 'b') | ('a' & 'c') | ('b' & 'c')"
    assert pg._at_least(["a", "b"], 2) == "('a' & 'b')"
    assert pg._at_least([], 1) is None
    assert pg._at_least([f"t{i}" for i in range(20)], 15) is None  # C(20,15) > MAX_COMBINATIONS


def test_quote_escapes_tsquery_specials():
    assert pg._quote("o'neil") == "'o''neil'"
    assert pg._quote("a\\b") == "'a\\\\b'"


def test_candidates_skip_common_terms():
    rows = {"agreement": 9000.0, "payment": 5000.0, "term": 3000.0}
    assert pg._candidates(["agreement", "brackenfield", "payment"], rows) == "'brackenfield'"
    assert pg._candidates(["agreement", "payment", "term"], rows) == "('term' & 'payment')"
    assert pg._candidates(["agreement"], rows) == "'agreement'"
    assert pg._candidates(["x", "y"], {}) == "'x' | 'y'"  # no statistics: every term selects
