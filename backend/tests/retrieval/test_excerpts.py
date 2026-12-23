from agentsearch.retrieval import excerpts as ex


def test_split_sentences_basic():
    s = ex.split_sentences("Revenue grew 10%. The board met on Monday! Was it good? Yes.\n\nNew para here.")
    assert s == ["Revenue grew 10%.", "The board met on Monday!", "Was it good?", "Yes.", "New para here."]


def test_split_keeps_decimals_and_lowercase_continuations():
    assert ex.split_sentences("Pi is 3.14 roughly, i.e. close. Next one.") == ["Pi is 3.14 roughly, i.e. close.", "Next one."]


def test_dedupe_preserves_order():
    assert ex.dedupe(["a b", "c d", "a b"]) == ["a b", "c d"]


def test_rrf_fusion_and_order():
    r = ex.rrf([["a", "b", "c"], ["b", "a", "d"]], k=60)
    ids = [i for i, _ in r]
    assert ids[:2] == ["a", "b"] or ids[:2] == ["b", "a"]
    assert dict(r)["a"] == dict(r)["b"] == 1 / 61 + 1 / 62
    assert set(ids) == {"a", "b", "c", "d"}
    assert ex.rrf([["x", "y"], ["x"]])[0][0] == "x"


def test_cap_per_doc():
    ranked = [("c1", "d1"), ("c2", "d1"), ("c3", "d1"), ("c4", "d1"), ("c5", "d2")]
    assert ex.cap_per_doc(ranked, 3) == ["c1", "c2", "c3", "c5"]


def _sents(n, words=10):
    return [f"Sentence {i} " + " ".join(["w"] * (words - 2)) + "." for i in range(n)]


def test_select_first_respects_budget():
    s = _sents(50)  # 13 tokens each
    out = ex.select_first(s, 120)
    assert ex.est_tokens(out) <= 120
    assert out.startswith("Sentence 0") and "Sentence 8" in out and "Sentence 9" not in out
    assert " … " not in out


def test_select_top_document_order_and_ellipsis():
    s = _sents(10)
    scores = [0.0] * 10
    scores[7] = 0.9
    scores[2] = 0.8
    scores[3] = 0.7
    out = ex.select_top(s, scores, 13 * 3)
    assert out.index("Sentence 2") < out.index("Sentence 3") < out.index("Sentence 7")
    assert "Sentence 3 " in out
    # 2 and 3 adjacent (space joined), 7 separate (ellipsis)
    assert out.count(" … ") == 1
    assert ex.est_tokens(out.replace("…", "")) <= 13 * 3 + 1


def test_select_top_budget_and_truncation():
    s = ["word " * 400]
    out = ex.select_top(s, [1.0], 120)
    assert ex.est_tokens(out) <= 125
    s2 = _sents(40)
    assert ex.est_tokens(ex.select_top(s2, list(range(40)), 250)) <= 250 + 2 * 1.3 * 1  # ellipsis tokens


def test_budgets_constants():
    assert ex.BUDGETS == {"fast": 120, "balanced": 250, "deep": 500}


def test_empty():
    assert ex.select_first([], 100) == "" and ex.select_top([], [], 100) == ""


def test_lexical_prefilter_keeps_relevant_deep_sentence_and_document_order():
    from agentsearch.retrieval.excerpts import lexical_prefilter

    sents = [f"Filler sentence {i} about office plants." for i in range(40)]
    sents[33] = "The Zephyr division quarterly revenue rose 9 percent."
    idx = lexical_prefilter(sents, "Zephyr quarterly revenue", 5)
    assert 33 in idx and 0 in idx and idx == sorted(idx) and len(idx) <= 5
    assert lexical_prefilter(sents[:3], "x", 5) == [0, 1, 2]
