"""Run timing end to end: emit timestamps reach run_event, GET /v1/runs/{id}?debug=1 shows the breakdown to
tenant admins only."""
import pytest

from .test_agent_runs import new_session, rows, stack, wait_run, world  # noqa: F401  (fixtures)

pytestmark = pytest.mark.integration


async def test_run_timing_breakdown_for_admins(world, tenant_factory):
    http = world["http"]  # the tenant's first user: admin
    sid = await new_session(http)
    # the research loop (a look-up would take the quick path: one LLM call, no tool steps)
    r = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": "What was quarterly revenue?",
                                                                     "tier": "lite", "mode": "research"})
    run_id = r.json()["run_id"]
    run = await wait_run(http, run_id)
    assert run["status"] == "completed" and run.get("timing") is None  # not without debug=1
    ev = await rows(world["tenant_id"], "SELECT seq, ts FROM run_event WHERE run_id = %s ORDER BY seq", (run_id,))
    ts = [e["ts"] for e in ev]
    assert ts == sorted(ts) and len(set(ts)) > 1  # emit time, not one flush time for every event
    t = (await http.get(f"/v1/runs/{run_id}", params={"debug": 1})).json()["timing"]
    assert t["has_emit_ts"] and t["total_ms"] > 0
    assert t["phases"]["search_ms"] > 0 and t["phases"]["finalize_ms"] > 0
    assert len(t["llm_calls"]) >= 2 and t["llm_calls"][0]["ms"] > 0
    assert [x["name"] for x in t["tools"]][:1] == ["search"] and "stages" in t["tools"][0]
    assert t["path"] == "research" and t["instant_search_ms"] > 0 and 0 <= t["ttfs_ms"] <= t["ttft_ms"]
    final = [e for e in await _sse_final(http, run_id)]
    assert final and "timing" not in final[0]  # debug data is not streamed


async def _sse_final(http, run_id):
    from .test_agent_runs import sse
    return [e["data"] for e in await sse(http, run_id) if e["event"] == "final"]


async def test_debug_needs_admin(world, tenant_factory):
    import httpx

    member = await tenant_factory("bob@acme.test", [], tenant=world["tenant"])
    async with httpx.AsyncClient(base_url=world["api"], headers={"Authorization": f"Bearer {member['api_key']}"},
                                 timeout=30) as http:
        sid = await new_session(http)
        r = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": "revenue?", "tier": "lite"})
        run_id = r.json()["run_id"]
        await wait_run(http, run_id)
        r = await http.get(f"/v1/runs/{run_id}", params={"debug": 1})
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
