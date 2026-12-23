"""Ingest S slice: a poisoned document does not fail its batch; systemic failures still retry the batch."""
import pytest

from agentsearch.ingest import writer
from agentsearch.workflows import connector_sync as cs


def _rec(sid: str) -> dict:
    return {"type": "record", "doc": {"source_id": sid, "title": f"T {sid}", "text": "x"}}


async def test_poisoned_document_is_skipped_and_batch_completes(monkeypatch):
    calls: list[str] = []

    async def upsert(tenant_id, connector_id, doc):
        calls.append(doc["source_id"])
        if doc["source_id"] == "poison":
            raise ValueError("embedding input rejected")
        return "new"

    monkeypatch.setattr(writer, "upsert_document", upsert)
    monkeypatch.setattr(writer.asyncio, "sleep", lambda *_: _noop())
    recs = [_rec("a"), _rec("poison"), _rec("c"), {"type": "unchanged", "source_id": "u", "revision": "r"}]
    res = await writer.process_records("t", "c", recs)
    assert res["upserted"] == 2 and res["skipped"] == 1  # the unchanged record needs no work
    assert calls.count("poison") == writer.DOC_ATTEMPTS  # retried in place once
    # first attempt of the batch: the other documents succeeded, so the poisoned one is skipped at once
    out = cs.settle(res, attempt=1)
    assert out["errors"] == []
    assert out["skips"] == [{"source_id": "poison", "title": "T poison", "reason": "index_failed",
                             "detail": "ValueError: embedding input rejected"}]


async def _noop():
    return None


def test_systemic_failure_retries_the_batch():
    res = {"upserted": 0, "skipped": 3, "deleted": 0, "skips": [],
           "errors": [{"source_id": "a", "error": "ConnectError"}, {"source_id": "b", "error": "ConnectError"}]}
    for attempt in (1, 2, 3):  # every document failed: never silently skipped, the sync fails instead
        with pytest.raises(RuntimeError, match="none succeeded"):
            cs.settle(res, attempt=attempt)


def test_lone_failing_document_retried_then_skipped():
    res = {"upserted": 0, "skipped": 5, "deleted": 0, "skips": [], "errors": [{"source_id": "a", "error": "E"}]}
    with pytest.raises(RuntimeError):
        cs.settle(res, attempt=1)
    assert cs.settle(res, attempt=3)["skips"][0]["reason"] == "index_failed"


def test_clean_batch_unchanged():
    res = {"upserted": 2, "skipped": 0, "deleted": 0, "skips": [], "errors": []}
    assert cs.settle(res, attempt=1) is res
