"""Per-run orchestration overhead (queue + other phases of the ?debug=1 timing) for lite chat runs, fake provider.
Prints the numbers; asserts a generous bound so a regression to multi-second scheduling fails."""
import statistics

import pytest

from .test_agent_runs import new_session, stack, wait_run, world  # noqa: F401  (fixtures)

pytestmark = pytest.mark.integration
N = 8


async def test_lite_run_overhead(world):
    http = world["http"]
    sid = await new_session(http)
    rows = []
    for i in range(N):
        r = await http.post(f"/v1/chat/sessions/{sid}/messages",
                            json={"message": f"What was quarterly revenue? ({i})", "tier": "lite"})
        run_id = r.json()["run_id"]
        run = await wait_run(http, run_id)
        assert run["status"] == "completed"
        t = (await http.get(f"/v1/runs/{run_id}", params={"debug": 1})).json()["timing"]
        rows.append(t)
    rows = rows[1:]  # the first run warms pools and caches
    med = {k: statistics.median(float(t["phases"][k] or 0) for t in rows) for k in ("queue_ms", "other_ms")}
    total = statistics.median(float(t["total_ms"]) for t in rows)
    overhead = [float(t["phases"]["queue_ms"] or 0) + float(t["phases"]["other_ms"] or 0) for t in rows]
    print(f"\nOVERHEAD lite runs n={len(rows)}: queue_ms median {med['queue_ms']:.1f}, other_ms median "
          f"{med['other_ms']:.1f}, overhead median {statistics.median(overhead):.1f} max {max(overhead):.1f}, "
          f"total_ms median {total:.1f}")
    assert statistics.median(overhead) < 1500
