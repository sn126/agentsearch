import statistics
import time
import uuid

import pytest

from agentsearch import auth
from agentsearch.retrieval import search
from agentsearch.types import SearchRequest

from ._retrieval_seed import purge_tenant_index, seed_connector, seed_doc

pytestmark = pytest.mark.integration

TOPICS = ["revenue", "hiring", "security audit", "product roadmap", "customer churn", "data retention"]


async def test_latency_per_mode(tenant_factory, capsys):
    a = await tenant_factory("alice@acme.test", ["eng"])
    tid = a["tenant_id"]
    try:
        cid = await seed_connector(tid)
        for i in range(50):
            t = TOPICS[i % len(TOPICS)]
            sents = [f"Item {i} sentence {j} discusses {t} and unrelated office matters." for j in range(30)]
            chunks = [" ".join(sents[k : k + 10]) for k in range(0, 30, 10)]
            await seed_doc(tid, cid, f"d{i}", f"{t.title()} note {i}", " ".join(sents),
                           ["public"] if i % 2 else ["group:eng"], chunks=chunks)
        p = await auth.principal_for_user(uuid.UUID(tid), uuid.UUID(a["user_id"]))
        rows = []
        for mode in ("fast", "balanced", "deep"):
            await search(p, SearchRequest(objective="customer churn", mode=mode))  # warm
            ts = []
            for k in range(10):
                t0 = time.perf_counter()
                r = await search(p, SearchRequest(objective=f"{TOPICS[k % 6]} summary",
                                                  queries=[TOPICS[(k + 1) % 6]], mode=mode))
                ts.append((time.perf_counter() - t0) * 1000)
                if k == 9:
                    rows.append(f"{mode} stages {r.timings_ms} n={len(r.results)}")
                assert r.results
            ts.sort()
            rows.append(f"{mode}: p50={statistics.median(ts):.0f}ms p95={ts[int(len(ts) * 0.95) - 1]:.0f}ms")
        with capsys.disabled():
            print("\nLATENCY(50 docs, 10 runs):", " | ".join(rows))
    finally:
        await purge_tenant_index(tid)
