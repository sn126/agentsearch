"""Ingest S slice end to end (task worker, Postgres, TEI): change detection before download through the
backend manifest, per-batch checkpoints and resume after a mid-sync crash, poisoned documents skipped.

The connector is an in-process fake of the Drive connector's read contract (list pages, `known` manifest,
`unchanged` records, checkpoint with stats), patched in for `run_op`; the real connector's behaviour is unit-tested
in connectors/tests/test_gdrive.py."""
import json
import uuid

import pytest
from support import allow_file_roots, wait_task, workers

from agentsearch import db
from agentsearch.workflows import connector_sync as cs

pytestmark = pytest.mark.integration


class FakeDrive:
    def __init__(self, n: int):
        self.files = {f"f{i:03}": {"rev": "r1", "text": f"document {i} about subject {i}", "mime": "doc"}
                      for i in range(n)}
        self.downloaded: list[str] = []
        self.calls: list[dict] = []
        self.crash_on_call: int | None = None
        self.unsupported: set[str] = set()

    async def run_op(self, kind, op, payload, timeout=None, on_record=None):
        assert op == "read"
        self.calls.append({"checkpoint": payload.get("checkpoint"), "known": dict(payload.get("known") or {})})
        if self.crash_on_call == len(self.calls):
            raise RuntimeError("simulated worker crash mid-sync")
        known = payload.get("known") or {}
        page = int((payload.get("checkpoint") or {}).get("page") or 0)
        ids = sorted(self.files)
        size = payload["max_records"]
        stats = {"listed": 0, "fetched": 0, "unchanged": 0, "downloaded": 0}
        while True:
            chunk = ids[page * size:(page + 1) * size]
            for sid in chunk:
                f = self.files[sid]
                stats["listed"] += 1
                if known.get(sid) == f["rev"]:
                    stats["unchanged"] += 1
                    on_record({"type": "unchanged", "source_id": sid, "revision": f["rev"]})
                    continue
                stats["fetched"] += 1
                if sid in self.unsupported:
                    on_record({"type": "skip", "source_id": sid, "title": sid, "reason": "unsupported",
                               "detail": "x", "revision": f["rev"]})
                    continue
                self.downloaded.append(sid)
                stats["downloaded"] += 1
                on_record({"type": "record", "doc": {"source_id": sid, "title": sid, "text": f["text"],
                                                     "acl": ["public"], "revision": f["rev"]}})
            page += 1
            done = page * size >= len(ids)
            if done or stats["fetched"] + size > size:
                break
        on_record({"type": "checkpoint", "done": done, "stats": stats,
                   "checkpoint": None if done else {"page": page}})
        return []


async def _connector(tenant_id, root) -> str:
    cid = str(uuid.uuid4())
    await allow_file_roots(tenant_id, root)
    async with db.tenant_conn(tenant_id) as conn:
        await conn.execute(
            "INSERT INTO connector (id, tenant_id, kind, name, config) VALUES (%s, %s, 'files', 'f', %s::jsonb)",
            (cid, tenant_id, json.dumps({"root": str(root)})))
    return cid


async def _sync(client, tid, cid) -> dict:
    return (await wait_task(await cs.start_sync(tid, cid)))["result"]


async def _q(tid, sql, *args):
    async with db.tenant_conn(tid) as conn:
        return await (await conn.execute(sql, args)).fetchall()


async def test_relist_of_unchanged_corpus_downloads_nothing(tenant_factory, tmp_path, monkeypatch, exclusive_infra):
    t = await tenant_factory()
    tid = t["tenant_id"]
    fake = FakeDrive(45)
    fake.unsupported = {"f007"}
    monkeypatch.setattr(cs, "run_op", fake.run_op)
    cid = await _connector(tid, tmp_path)
    async with workers() as client:
        res = await _sync(client, tid, cid)
        assert res["status"] == "completed" and res["upserted"] == 44 and res["skipped"] == 1
        assert res["stats"]["batches"] == 3 and res["stats"]["downloaded"] == 44
        revs = await _q(tid, "SELECT source_revision FROM document")
        assert len(revs) == 44 and {r["source_revision"] for r in revs} == {"r1"}

        # full re-list (checkpoint cleared, as `resync-acl` does): nothing is downloaded; the skipped file is
        # reported again from connector_skip without a download
        async with db.tenant_conn(tid) as conn:
            await conn.execute("UPDATE connector SET checkpoint = NULL WHERE id = %s", (cid,))
        fake.downloaded.clear()
        res = await _sync(client, tid, cid)
        assert fake.downloaded == []
        assert res["status"] == "completed" and res["upserted"] == 0 and res["unchanged"] == 44
        assert res["skipped"] == 1 and res["skip_reasons"] == {"unsupported": 1}
        assert res["stats"]["downloaded"] == 0 and res["stats"]["batches"] == 1
        run = (await _q(tid, "SELECT stats FROM sync_run ORDER BY started_at DESC LIMIT 1"))[0]
        assert run["stats"]["unchanged"] == 45 and "fetch_ms" in run["stats"]

        # one file changes at the source: only it is downloaded
        fake.files["f010"]["rev"] = "r2"
        fake.files["f010"]["text"] = "document ten, revised"
        async with db.tenant_conn(tid) as conn:
            await conn.execute("UPDATE connector SET checkpoint = NULL WHERE id = %s", (cid,))
        res = await _sync(client, tid, cid)
        assert fake.downloaded == ["f010"] and res["upserted"] == 1
        d = (await _q(tid, "SELECT version, source_revision FROM document WHERE source_id = 'f010'"))[0]
        assert d["version"] == 2 and d["source_revision"] == "r2"


async def test_resume_after_mid_sync_crash(tenant_factory, tmp_path, monkeypatch, exclusive_infra):
    t = await tenant_factory()
    tid = t["tenant_id"]
    fake = FakeDrive(70)  # 4 batches of 20
    fake.crash_on_call = 3  # batches 1 and 2 commit, then the connector call for batch 3 dies (3 attempts)
    monkeypatch.setattr(cs, "run_op", fake.run_op)
    cid = await _connector(tid, tmp_path)
    async with workers() as client:
        res = await _sync(client, tid, cid)
        # attempt 3 crashed; the activity was retried (calls 4, 5 succeed) - a worker restart is the same
        # path: the sync task resumes from its last checkpoint, not from the start
        assert res["status"] == "completed"
        assert sorted(fake.downloaded) == sorted(fake.files)  # every file downloaded exactly once
        assert len(fake.downloaded) == len(set(fake.downloaded))

    # Hard crash: the whole sync dies after batch 2 (every retry fails), then a new sync resumes from the
    # checkpoint persisted per batch instead of re-listing from the start.
    t2 = await tenant_factory(email="b@acme.test")
    tid2 = t2["tenant_id"]
    fake2 = FakeDrive(70)
    fake2.dead = False

    async def run_op(*a, **k):  # after batch 2 is committed, every attempt of batch 3 dies
        if len(fake2.calls) >= 2 and fake2.dead is not None:
            fake2.calls.append({"checkpoint": a[2].get("checkpoint")})
            raise RuntimeError("simulated crash")
        return await fake2.run_op(*a, **k)

    monkeypatch.setattr(cs, "run_op", run_op)
    cid2 = await _connector(tid2, tmp_path)
    async with workers() as client:
        res = await _sync(client, tid2, cid2)
        assert res["status"] == "failed" and res["upserted"] == 40
        cp = (await _q(tid2, "SELECT checkpoint FROM connector"))[0]["checkpoint"]
        assert cp == {"page": 2}
        first = list(fake2.downloaded)
        fake2.dead = None  # the worker is back
        n_before = len(fake2.calls)
        res = await _sync(client, tid2, cid2)
        assert res["status"] == "completed" and res["upserted"] == 30
        assert fake2.calls[n_before]["checkpoint"] == {"page": 2}  # resumed, not restarted
        resumed = fake2.downloaded[len(first):]
        assert not set(resumed) & set(first) and len(resumed) == 30
        assert (await _q(tid2, "SELECT count(*) AS n FROM document"))[0]["n"] == 70


async def test_poisoned_document_does_not_fail_its_batch(tenant_factory, tmp_path, monkeypatch, exclusive_infra):
    t = await tenant_factory()
    tid = t["tenant_id"]
    fake = FakeDrive(10)
    monkeypatch.setattr(cs, "run_op", fake.run_op)
    from agentsearch.ingest import writer
    real = writer.upsert_document

    async def upsert(tenant_id, connector_id, doc):
        if doc["source_id"] == "f004":
            raise ValueError("poisoned document")
        return await real(tenant_id, connector_id, doc)

    monkeypatch.setattr(writer, "upsert_document", upsert)
    cid = await _connector(tid, tmp_path)
    async with workers() as client:
        res = await _sync(client, tid, cid)
    assert res["status"] == "completed" and res["upserted"] == 9 and res["errors"] == 0
    assert res["skip_reasons"] == {"index_failed": 1}
    assert len(fake.calls) == 1  # the batch was not retried
    run = (await _q(tid, "SELECT skipped FROM sync_run"))[0]["skipped"]
    assert run["files"][0]["source_id"] == "f004" and "poisoned" in run["files"][0]["detail"]
