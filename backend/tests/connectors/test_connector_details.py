from datetime import UTC, datetime

from agentsearch.api.routers.connectors import _last_run, merge_skips

T1, T2 = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)
f = lambda sid, reason: {"source_id": sid, "title": sid, "reason": reason, "detail": None, "uri": None}


def test_merge_skips_newest_wins_and_indexed_dropped():
    runs = [  # newest first
        {"status": "completed", "started_at": T2, "skipped": {"reasons": {"no_text": 1}, "files": [f("a", "no_text")]}},
        {"status": "completed", "started_at": T1,
         "skipped": {"reasons": {"too_large": 1, "unsupported": 2},
                     "files": [f("a", "too_large"), f("b", "unsupported"), f("c", "unsupported")]}},
    ]
    files, reasons = merge_skips(runs, indexed={"c"})
    assert [(x["source_id"], x["reason"], x["at"]) for x in files] == [("a", "no_text", T2), ("b", "unsupported", T1)]
    assert reasons == {"no_text": 1, "unsupported": 1}


def test_merge_skips_uses_complete_counts_of_a_capped_run():
    runs = [{"status": "completed", "started_at": T1,
             "skipped": {"reasons": {"unsupported": 900}, "files": [f(str(i), "unsupported") for i in range(200)]}}]
    files, reasons = merge_skips(runs, indexed=set())
    assert len(files) == 200 and reasons == {"unsupported": 900}


def test_last_run_has_skip_fields():
    r = {"id": "r", "status": "completed", "started_at": T1, "finished_at": T2, "docs_upserted": 3,
         "docs_deleted": 0, "docs_skipped": 2, "docs_unchanged": 7, "errors": [],
         "skipped": {"reasons": {"no_text": 2}, "files": []}}
    out = _last_run(r)
    assert out["docs_skipped"] == 2 and out["docs_unchanged"] == 7 and out["skip_reasons"] == {"no_text": 2}
    assert out["errors"] == 0 and out["error"] is None
