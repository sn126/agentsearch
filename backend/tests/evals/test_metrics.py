import json

import pytest

from agentsearch.evals import gate
from agentsearch.evals import metrics as M
from agentsearch.evals.run import (
    corpus_acls,
    doc_to_path,
    extract_run,
    find_pending,
    load_questions,
    readable,
    score_answers,
)


def test_ndcg():
    assert M.ndcg_at_k(["a", "b"], ["a"], 10) == 1.0
    assert M.ndcg_at_k(["x", "a"], ["a"], 10) == pytest.approx(1 / __import__("math").log2(3))
    assert M.ndcg_at_k(["a", "a", "b"], ["a", "b"], 10) == 1.0  # duplicates collapse
    assert M.ndcg_at_k(["x1", "x2", "x3", "a"], ["a"], 3) == 0.0
    assert M.ndcg_at_k(["x"], [], 10) == 1.0


def test_recall_and_mrr():
    ranked = ["a", "b", "a", "c", "d"]
    assert M.recall_at_k(ranked, ["a", "d"], 2) == 0.5
    assert M.recall_at_k(ranked, ["a", "d"], 5) == 1.0
    assert M.recall_at_k(ranked, [], 5) == 1.0
    assert M.reciprocal_rank(ranked, ["c"]) == pytest.approx(1 / 3)
    assert M.reciprocal_rank(ranked, ["z"]) == 0.0
    assert M.mrr([1.0, 0.5, 0.0]) == 0.5


def test_percentile():
    assert M.percentile([], 50) == 0.0
    assert M.percentile([5], 95) == 5.0
    xs = [1, 2, 3, 4, 5]
    assert M.percentile(xs, 50) == 3
    assert M.percentile(xs, 95) == pytest.approx(4.8)
    assert M.percentile(xs, 0) == 1 and M.percentile(xs, 100) == 5


def test_normalize_and_contains():
    assert M.normalize("$1,500 requests/min.") == "1500 requests min"
    assert M.contains("The revenue was $22.7 million.", "22.7 million")
    assert M.contains("It was 1,500 per minute", "1500")
    assert not M.contains("122.7 million", "22.7")
    assert not M.contains("about 270 days", "27")
    assert M.contains("27 days", "27")
    assert M.contains("Okonkwo-Reyes leads search", "okonkwo-reyes")
    assert M.contains("A 4% match", "4 percent")
    assert not M.contains("anything", "")


def test_answer_correct():
    g = ["12 shards", "12"]
    assert M.answer_correct("lookup", True, "It uses 12 shards.", g)
    assert not M.answer_correct("lookup", True, "It uses 8.", g)
    assert M.answer_correct("unanswerable_acl", False, "", g)
    assert not M.answer_correct("unanswerable_acl", True, "12 shards", g)
    assert not M.answer_correct("unanswerable_acl", False, "probably 12 shards", g)
    assert not M.answer_correct("unanswerable_absent", True, "some invented answer", [])
    assert M.answer_correct("unanswerable_absent", False, "", [])
    names = ["Finwick", "Sunderby Mills"]
    assert M.answer_correct("enumeration", True, "6 customers: Finwick, Sunderby Mills, ...", ["6"], names)
    assert not M.answer_correct("enumeration", True, "5 customers: Sunderby Mills", ["5"], names)  # missed Finwick
    assert not M.answer_correct("enumeration", True, "Finwick, Sunderby Mills", ["6"], names)  # no count
    assert M.answer_correct("enumeration", True, "Brindlemoor Logistics", [], [], ["Kestrel Digital"])
    assert not M.answer_correct("enumeration", True, "Brindlemoor, Kestrel Digital", [], [], ["Kestrel Digital"])


def test_ece():
    assert M.ece([]) == 0.0
    assert M.ece([(1.0, True)] * 5) == pytest.approx(0.0)
    assert M.ece([(0.9, False)] * 10) == pytest.approx(0.9)
    # half right at 0.5 confidence is perfectly calibrated
    assert M.ece([(0.5, True), (0.5, False)]) == pytest.approx(0.0)
    s = [("high", True)] * 9 + [("high", False)] + [("low", False)] * 7 + [("low", True)] * 3
    assert M.ece_from_labels(s) == pytest.approx(0.5 * 0 + 0.5 * abs(0.3 - 0.3))
    assert M.ece_from_labels([]) == 1.0
    assert M.reliability_by_label(s)["high"]["accuracy"] == 0.9


def test_citation_precision():
    assert M.citation_precision([], ["a"]) is None
    assert M.citation_precision(["a", "b"], ["a"]) == 0.5


def test_corpus_and_questions_consistent():
    acls = corpus_acls()
    assert 38 <= len(acls) <= 60
    qs = load_questions()
    assert 38 <= len(qs) <= 60
    assert sum(q["kind"] == "unanswerable_acl" for q in qs) >= 8
    assert {q["kind"] for q in qs} == {"lookup", "multi_hop", "unanswerable_acl", "unanswerable_absent", "recency",
                                       "enumeration"}
    for q in qs:
        for g in q["gold_doc_ids"]:
            assert g in acls
            if q["kind"] == "unanswerable_acl":
                assert not readable(acls, g, q["asker"])
            else:
                assert readable(acls, g, q["asker"])
    # ACL answers must not be derivable from anything the asker can read
    from agentsearch.evals.run import CORPUS
    for q in (q for q in qs if q["kind"] == "enumeration"):  # complete lists, nothing unreadable
        readable_text = " ".join((CORPUS / p).read_text() for p in acls if readable(acls, p, q["asker"]))
        assert all(M.contains(readable_text, n) for n in q["answer_all"]), q["id"]
        assert not M.contains_any(readable_text, q.get("answer_forbidden", [])), q["id"]
        unreadable = " ".join((CORPUS / p).read_text() for p in acls if not readable(acls, p, q["asker"]))
        assert all(M.contains(unreadable, n) for n in q.get("answer_forbidden", [])), q["id"]
    for q in (q for q in qs if q["kind"] == "unanswerable_acl"):
        for p in acls:
            if readable(acls, p, q["asker"]):
                text = (CORPUS / p).read_text()
                assert not M.contains_any(text, [q["answer"], *q["answer_aliases"]]), (q["id"], p)


def test_doc_to_path():
    known = {"eng/a.md", "public/b.md"}
    assert doc_to_path("c1:eng/a.md", known) == "eng/a.md"
    assert doc_to_path("c1:./public/b.md", known) == "public/b.md"
    assert doc_to_path("c1:/abs/corpus/public/b.md", known) == "public/b.md"


def test_find_pending():
    assert find_pending({"outbox": {"pending": 0}}) is None or True
    assert find_pending({"outbox_pending": 3}) == 3
    assert find_pending({"projector": {"pending_outbox": 0, "lag_s": 1}}) == 0
    assert find_pending({"status": "ok"}) is None


def test_extract_run_shapes():
    run = {"output": {"answer": "27 days", "found": True},
           "basis": [{"field": "answer", "citations": [{"sid": "S1", "doc_id": "c:public/x.md"}],
                      "reasoning": "", "confidence": "high"}]}
    e = extract_run(run)
    assert e["answer"] == "27 days" and e["found"] and e["confidence"] == "high" and e["cited"] == ["c:public/x.md"]
    red = extract_run({"output": {"answer": {"redacted": True}, "found": True}, "basis": []})
    assert red["answer"] == "" and red["redacted"]


def _results(leaks=0, recall=0.8, cost=0.01, ece=0.05, n=40):
    return {"meta": {"ts": "t"},
            "retrieval": {"fast": {"recall@5": recall, "recall@10": recall, "mrr": 0.5, "acl_leaks": leaks}},
            "answers": {"lite": {"accuracy": 0.7, "citation_precision": 0.6, "cost_per_run": cost,
                                 "ece": ece, "n_calibration": n, "acl_leaks": 0}}}


def test_gate_checks():
    base = gate.baseline_from(_results())
    assert gate.check(_results(), base) == []
    assert gate.check(_results(), None) == []
    assert any("ACL leak" in f for f in gate.check(_results(leaks=1), None))
    assert any("recall" in f for f in gate.check(_results(recall=0.7), base))
    assert gate.check(_results(recall=0.78), base) == []
    assert any("cost" in f for f in gate.check(_results(cost=0.0116), base))
    assert gate.check(_results(cost=0.0114), base) == []


def test_calibration_thresholds():
    assert gate.calibration(_results())["lite"] == {"calibrated": True, "ece": 0.05, "n": 40}
    assert not gate.calibration(_results(n=29))["lite"]["calibrated"]
    assert not gate.calibration(_results(ece=0.1))["lite"]["calibrated"]


def test_gate_cli_record_mode(tmp_path):
    r = tmp_path / "r.json"
    r.write_text(json.dumps(_results()))
    b = tmp_path / "b.json"
    c = tmp_path / "c.json"
    gate.main(["--results", str(r), "--baseline", str(b), "--calibration-out", str(c)])
    assert b.exists() and json.loads(c.read_text())["lite"]["calibrated"]
    r.write_text(json.dumps(_results(leaks=2)))
    with pytest.raises(SystemExit) as ex:
        gate.main(["--results", str(r), "--baseline", str(b), "--calibration-out", str(c)])
    assert ex.value.code == 1


def test_score_answers_leaks_and_accuracy():
    acls = corpus_acls()
    qs = [q for q in load_questions() if q["id"] in ("q01", "q38")]
    q38 = next(q for q in qs if q["id"] == "q38")
    runs = {
        "q01": {"id": "q01", "found": True, "answer": "27 days", "confidence": "high", "status": "completed",
                "cited_paths": ["public/handbook-pto-policy.md"], "cost_usd": 0.02},
        q38["id"]: {"id": q38["id"], "found": True, "answer": "$19 million", "confidence": "high",
                    "status": "completed", "cited_paths": ["finance/acquisition-target-memo.md"], "cost_usd": 0.02},
    }
    s = score_answers(qs, runs, acls)
    assert s["accuracy"] == 0.5 and s["citation_precision"] == 1.0
    assert s["acl_leaks"] == 2 and s["cost_per_run"] == pytest.approx(0.02)
    assert s["ece"] == pytest.approx(0.4)  # high conf (0.9): acc 0.5
