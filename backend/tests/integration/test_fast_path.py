"""Chat fast path and autocomplete end to end: real API + gateway (fake provider) + task worker + retrieval.

- POST returns the instant sources, filtered by the caller's permissions (acl_set visibility, deny wins);
- the run's event stream starts with them (routing, step-0 search, sources) before any answer token;
- quick answers cite [Sn] of readable sources only; enumeration goes to the research loop; Research deeper;
- /v1/suggest never suggests a title or phrase derived from a document the caller cannot read, nor another user's
  questions.
"""
import uuid

import pytest

from agentsearch import acl, auth, db
from agentsearch.api.routers.suggest import clean_title, suggest

from ._retrieval_seed import seed_doc
from .test_agent_runs import new_session, sse, stack, wait_run, world  # noqa: F401 - fixtures

pytestmark = pytest.mark.integration


async def _bob(world, tenant_factory, groups=None):
    """A second user of the same tenant (no eng group): sees the public doc only."""
    info = await tenant_factory("bob@acme.test", groups or [], tenant=world["tenant"])
    import httpx
    return info, httpx.AsyncClient(base_url=world["api"], headers={"Authorization": f"Bearer {info['api_key']}"},
                                   timeout=60)


async def test_quick_path_instant_sources_event_order_and_acl(world, tenant_factory):
    _bob_info, http = await _bob(world, tenant_factory)
    async with http:
        r = await http.post("/v1/chat/messages", json={"message": "What was quarterly revenue?", "tier": "lite"})
        assert r.status_code == 202, r.text
        acc = r.json()
        assert acc["path"] == "quick" and acc["reason"] == "lookup" and acc["session_id"]
        assert [s["doc_id"] for s in acc["sources"]] == [world["docs"]["public"]]  # eng doc filtered out
        assert acc["sources"][0]["sid"] == "S1" and acc["sources"][0]["label"] and "12 million" in \
            acc["sources"][0]["excerpt"]
        evs = await sse(http, acc["run_id"])
        types = [e["event"] for e in evs]
        assert types[:6] == ["state", "state", "tool_call", "source", "tool_result", "progress"], types
        assert evs[1]["data"] == {"state": "routing", "path": "quick", "reason": "lookup"}
        first_delta = types.index("delta")
        assert first_delta > types.index("source") and types[-1] == "final"
        assert "tool_call" not in types[6:]  # one LLM call, no tools
        blob = str(evs)
        assert world["docs"]["eng"] not in blob and "4 million" not in blob
        run = await wait_run(http, acc["run_id"])
        assert run["status"] == "completed" and run["output"]["path"] == "quick"
        assert "[S1]" in run["output"]["answer"] and not run["output"].get("limit_reached")
        assert {c["doc_id"] for c in run["basis"]["answer"]["citations"]} == {world["docs"]["public"]}  # [S2]: none
        s = (await http.get(f"/v1/chat/sessions/{acc['session_id']}")).json()
        assert s["title"] == "What was quarterly revenue?" and s["messages"][1]["path"] == "quick"


async def test_enumeration_goes_to_research_seeded_and_research_deeper(world):
    http = world["http"]
    sid = await new_session(http)
    r = await http.post(f"/v1/chat/sessions/{sid}/messages",
                        json={"message": "List all documents about quarterly revenue", "tier": "lite"})
    acc = r.json()
    assert r.status_code == 202 and acc["path"] == "research" and acc["reason"] == "enumeration"
    assert {s["doc_id"] for s in acc["sources"]} == set(world["docs"].values())
    evs = await sse(http, acc["run_id"])
    calls = [e for e in evs if e["event"] == "tool_call"]
    assert calls[0]["data"]["step"] == 0 and len(calls) >= 2 and calls[1]["data"]["step"] >= 1  # the loop searched
    run = await wait_run(http, acc["run_id"])
    assert run["status"] == "completed" and run["output"]["path"] == "research"
    # Research deeper on a quick answer: the same question with mode research, in the same session
    q = await http.post(f"/v1/chat/sessions/{sid}/messages",
                        json={"message": "What was quarterly revenue?", "tier": "lite", "mode": "research"})
    assert q.status_code == 202 and q.json()["path"] == "research" and q.json()["reason"] == "requested"
    await wait_run(http, q.json()["run_id"])
    # the admin's debug view reports time to first source / token and the path
    t = (await http.get(f"/v1/runs/{acc['run_id']}", params={"debug": "1"})).json()["timing"]
    assert t["path"] == "research" and t["ttfs_ms"] is not None and t["ttft_ms"] is not None
    assert t["instant_search_ms"] is not None and t["ttfs_ms"] <= t["ttft_ms"]


async def test_follow_up_in_a_session_goes_to_research(world):
    http = world["http"]
    sid = await new_session(http)
    r = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": "What was quarterly revenue?",
                                                                     "tier": "lite"})
    await wait_run(http, r.json()["run_id"])
    r2 = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": "and in Q2?", "tier": "lite"})
    assert r2.json()["path"] == "research" and r2.json()["reason"] == "follow_up"
    await wait_run(http, r2.json()["run_id"])


# ---------------------------------------------------------------- autocomplete


async def _connector(tid):
    cid = str(uuid.uuid4())
    async with db.tenant_conn(tid) as conn:
        await conn.execute("INSERT INTO connector (id, tenant_id, kind, name) VALUES (%s, %s, 'gdrive', 'Drive')",
                           (cid, tid))
    return cid


async def _doc(tid, cid, key, title, allow, deny=(), deleted=False):
    doc_id = f"{cid}:{key}"
    async with db.tenant_conn(tid) as conn:
        await conn.execute(
            """INSERT INTO document (tenant_id, id, connector_id, source_id, title, uri, content_hash, deleted)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (tid, doc_id, cid, key, title, f"https://docs.google.com/document/d/{key}", uuid.uuid4().hex, deleted))
        for pr in allow:
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s,%s,%s)",
                               (tid, doc_id, pr))
        for pr in deny:
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal, effect) "
                               "VALUES (%s,%s,%s,'deny')", (tid, doc_id, pr))
    return doc_id


async def _principal(info):
    return await auth.principal_for_user(uuid.UUID(info["tenant_id"]), uuid.UUID(info["user_id"]))


async def test_suggest_never_derives_from_unreadable_documents(tenant_factory):
    alice = await tenant_factory("alice@acme.test", ["eng"])
    tid = alice["tenant_id"]
    bob = await tenant_factory("bob@acme.test", [], tenant=alice["tenant"])
    carol = await tenant_factory("carol@acme.test", ["eng", "contractors"], tenant=alice["tenant"])
    cid = await _connector(tid)
    titles = {
        "pub": ("Larkspur Public FAQ", ["public"], []),
        "pub2": ("Larkspur Public Roadmap", ["public"], []),
        "eng": ("Larkspur Acquisition Memo", ["group:eng"], []),
        "eng2": ("Larkspur Acquisition Price Model", ["group:eng"], []),
        "deny": ("Larkspur Zebra Contractor Plan", ["group:eng"], ["group:contractors"]),
        "del": ("Larkspur Quokka Deleted Draft", ["public"], []),
    }
    ids = {}
    for k, (title, allow, deny) in titles.items():
        ids[k] = await _doc(tid, cid, k, title, allow, deny, deleted=(k == "del"))
    async with db.tenant_conn(tid) as conn:  # alice asked a question earlier
        await conn.execute(
            """INSERT INTO run (id, tenant_id, user_id, kind, tier, status, input)
               VALUES (%s, %s, %s, 'chat', 'lite', 'completed', %s)""",
            (uuid.uuid4(), tid, alice["user_id"], '{"message": "larkspur acquisition price?"}'))

    words = sorted({w.lower() for t, _, _ in titles.values() for w in t.split()})
    prefixes = sorted({w[:n] for w in words for n in (2, 3, 4, len(w))} | {"larkspur a", "larkspur acquisition",
                                                                           "larkspur z", "larkspur q", ""})
    for who in (alice, bob, carol):
        p = await _principal(who)
        async with db.tenant_conn(tid) as conn:
            readable = set(await acl.readable_docs(conn, p, list(ids.values())))
        visible_titles = [clean_title(titles[k][0]).lower() for k, d in ids.items() if d in readable]
        for q in prefixes:
            out = (await suggest(q=q, limit=15, p=p))["suggestions"]
            for s in out:
                if s["kind"] == "title":
                    assert s["doc_id"] in readable, (who["user_id"], q, s)
                elif s["kind"] == "phrase":
                    assert any(s["text"].lower() in t for t in visible_titles), (q, s)
                else:
                    assert who is alice and s["text"] == "larkspur acquisition price?", (q, s)
    # spot checks: what each user sees
    bob_p, carol_p, alice_p = await _principal(bob), await _principal(carol), await _principal(alice)
    bob_lark = (await suggest(q="lark", limit=15, p=bob_p))["suggestions"]
    assert {s["text"] for s in bob_lark if s["kind"] == "title"} == {"Larkspur Public FAQ", "Larkspur Public Roadmap"}
    assert "Larkspur Public" in {s["text"] for s in bob_lark if s["kind"] == "phrase"}
    assert not [s for s in (await suggest(q="zebra", limit=15, p=carol_p))["suggestions"]]  # deny wins
    assert [s["text"] for s in (await suggest(q="zebra", limit=15, p=alice_p))["suggestions"]
            if s["kind"] == "title"] == ["Larkspur Zebra Contractor Plan"]
    assert not (await suggest(q="quokka", limit=15, p=alice_p))["suggestions"]  # deleted
    recent = (await suggest(q="", limit=15, p=alice_p))["suggestions"]
    assert recent == [{"kind": "query", "text": "larkspur acquisition price?"}]
    assert (await suggest(q="", limit=15, p=bob_p))["suggestions"] == []  # never another user's questions
    acq = (await suggest(q="larkspur acq", limit=15, p=alice_p))["suggestions"]
    assert acq[0]["kind"] == "query" and {"Larkspur Acquisition"} <= {s["text"] for s in acq}


async def test_suggest_endpoint_over_http(world):
    http = world["http"]
    await seed_doc(world["tenant_id"], world["connector_id"], "kestrel.md", "Kestrel Onboarding Guide",
                   "Kestrel onboarding steps.", ["public"])
    r = await http.get("/v1/suggest", params={"q": "kestrel onb"})
    assert r.status_code == 200
    body = r.json()
    assert body["took_ms"] >= 0 and body["suggestions"][0]["kind"] == "title"
    assert body["suggestions"][0]["text"] == "Kestrel Onboarding Guide" and body["suggestions"][0]["label"]
