"""Server-side chat history, usable citations, first-run guidance.
Fixtures and helpers come from test_agent_runs (real API, gateway with the fake provider, task worker)."""
import uuid

import httpx
import pytest

from agentsearch import audit, db

from .test_agent_runs import new_session, stack, wait_run, world  # noqa: F401  (fixtures)

pytestmark = pytest.mark.integration


async def ask(http, sid, message="What was quarterly revenue?") -> dict:
    r = await http.post(f"/v1/chat/sessions/{sid}/messages", json={"message": message, "tier": "lite"})
    assert r.status_code == 202, r.text
    run = await wait_run(http, r.json()["run_id"])
    assert run["status"] == "completed", run
    return run


async def member_client(world, email="bob@acme.test", groups=()):
    r = await world["http"].post("/v1/tenant/users", json={"email": email, "groups": list(groups)})
    assert r.status_code == 201, r.text
    return httpx.AsyncClient(base_url=str(world["http"].base_url),
                             headers={"Authorization": f"Bearer {r.json()['api_key']}"}, timeout=60)


async def audit_rows(tid, action, doc_id=None):
    await audit.drain()
    async with db.system_conn() as conn:
        rows = await (await conn.execute("SELECT * FROM access_log WHERE tenant_id = %s AND action = %s ORDER BY id",
                                         (tid, action))).fetchall()
    return [r for r in rows if doc_id is None or doc_id in r["doc_ids"]]


# ---------------------------------------------------------------- item 17: server-side history


async def test_sessions_are_private_listed_renamed_deleted_and_reopen_anywhere(world):
    admin, tid = world["http"], world["tenant_id"]
    bob = await member_client(world)
    async with bob:
        s1 = await new_session(admin)
        await ask(admin, s1)
        s2 = await new_session(admin)
        bsid = await new_session(bob)
        await ask(bob, bsid, "bob only question")

        # the list: own sessions only, newest activity first, with counts and a preview
        lst = (await admin.get("/v1/chat/sessions")).json()
        assert [s["id"] for s in lst["sessions"]] == [s2, s1]
        first = next(s for s in lst["sessions"] if s["id"] == s1)
        assert first["message_count"] == 2 and first["last_message_preview"] == "What was quarterly revenue?"
        assert first["updated_at"] >= first["created_at"] and lst["next_cursor"] is None
        empty = next(s for s in lst["sessions"] if s["id"] == s2)
        assert empty["message_count"] == 0 and empty["last_message_preview"] == ""
        assert bsid not in {s["id"] for s in lst["sessions"]}  # an admin does not see others' sessions
        assert [s["id"] for s in (await bob.get("/v1/chat/sessions")).json()["sessions"]] == [bsid]

        # private: not readable, renamable or deletable by anyone else, admin included
        assert (await admin.get(f"/v1/chat/sessions/{bsid}")).status_code == 404
        assert (await admin.patch(f"/v1/chat/sessions/{bsid}", json={"title": "x"})).status_code == 404
        assert (await admin.delete(f"/v1/chat/sessions/{bsid}")).status_code == 404
        assert (await bob.get(f"/v1/chat/sessions/{s1}")).status_code == 404

        # reopen elsewhere: a fresh client with the same key sees messages, answers and readable citations
        async with httpx.AsyncClient(base_url=str(admin.base_url), headers=dict(admin.headers), timeout=60) as other:
            sess = (await other.get(f"/v1/chat/sessions/{s1}")).json()
        assert [m["role"] for m in sess["messages"]] == ["user", "assistant"]
        ans = sess["messages"][1]
        assert "[S1]" in ans["content"]
        cits = ans["basis"]["answer"]["citations"]
        assert cits and all(c["label"].startswith("Files · ") and c["source_name"] == "seed" for c in cits)
        assert {c["title"] for c in cits} == {"Revenue summary", "Engineering revenue notes"}
        assert all("file:" not in str(c) and "/" + "Users" not in str(c) for c in cits)
        assert (await audit_rows(tid, "run_read"))  # reading a session is audited

        # rename and delete
        r = await admin.patch(f"/v1/chat/sessions/{s1}", json={"title": "  Revenue chat "})
        assert r.status_code == 200 and r.json() == {"id": s1, "title": "Revenue chat"}
        assert (await admin.patch(f"/v1/chat/sessions/{s1}", json={"title": "  "})).status_code == 422
        assert (await admin.get(f"/v1/chat/sessions/{s1}")).json()["title"] == "Revenue chat"
        assert (await admin.delete(f"/v1/chat/sessions/{s1}")).status_code == 204
        assert (await admin.get(f"/v1/chat/sessions/{s1}")).status_code == 404
        assert (await admin.get(f"/v1/runs/{sess['messages'][1]['run_id']}")).status_code == 404  # its runs go too
        assert s1 not in {s["id"] for s in (await admin.get("/v1/chat/sessions")).json()["sessions"]}


async def test_session_list_pages_with_a_cursor(world):
    http = world["http"]
    ids = [await new_session(http) for _ in range(3)]
    p1 = (await http.get("/v1/chat/sessions", params={"limit": 2})).json()
    assert len(p1["sessions"]) == 2 and p1["next_cursor"]
    p2 = (await http.get("/v1/chat/sessions", params={"limit": 2, "cursor": p1["next_cursor"]})).json()
    got = [s["id"] for s in p1["sessions"] + p2["sessions"]]
    assert got == ids[::-1] and p2["next_cursor"] is None
    assert (await http.get("/v1/chat/sessions", params={"cursor": "garbage"})).status_code == 422


async def test_session_list_hides_old_empty_sessions(world):
    http = world["http"]
    old, fresh = await new_session(http), await new_session(http)
    async with db.system_conn() as conn:
        await conn.execute("UPDATE chat_session SET created_at = now() - interval '2 hours' WHERE id = %s", (old,))
    ids = {s["id"] for s in (await http.get("/v1/chat/sessions")).json()["sessions"]}
    assert fresh in ids and old not in ids
    assert (await http.get(f"/v1/chat/sessions/{old}")).status_code == 200  # still openable by link


# ---------------------------------------------------------------- item 11: citations and the document viewer


async def test_document_view_is_acl_checked_audited_and_never_shows_paths(world):
    admin, tid = world["http"], world["tenant_id"]
    pub, eng = world["docs"]["public"], world["docs"]["eng"]
    bob = await member_client(world)  # no groups: cannot read the eng-only document
    async with bob:
        r = await bob.get(f"/v1/documents/{pub}")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["title"] == "Revenue summary" and d["label"] == "Files · Revenue summary"
        assert d["source_name"] == "seed" and d["source_kind"] == "files" and d["external_url"] is None
        assert "12 million dollars" in d["content"] and "file:" not in r.text
        assert (await bob.get(f"/v1/documents/{eng}")).status_code == 404  # not readable == not found
        assert (await bob.get(f"/v1/documents/{uuid.uuid4()}:nope.md")).status_code == 404
    assert (await admin.get(f"/v1/documents/{eng}")).status_code == 200  # alice is in eng
    reads = await audit_rows(tid, "document_read")
    ok = [r for r in reads if pub in r["doc_ids"]]
    assert len(ok) == 1 and ok[0]["actor_kind"] == "human" and ok[0]["denied_count"] == 0
    assert any(eng in r["doc_ids"] for r in reads)  # alice's read
    assert sum(r["denied_count"] for r in reads) == 2  # bob's two refused reads
    # a service account without extract/search/chat/research scope is refused
    sa = await admin.post("/v1/tenant/service-accounts", json={"name": "mon", "scopes": ["monitors"]})
    assert sa.status_code == 201, sa.text
    async with httpx.AsyncClient(base_url=str(admin.base_url), timeout=30,
                                 headers={"Authorization": f"Bearer {sa.json()['api_key']}"}) as svc:
        assert (await svc.get(f"/v1/documents/{pub}")).status_code == 403


async def test_search_results_name_the_source_and_hide_server_paths(world):
    r = await world["http"].post("/v1/search", json={"objective": "quarterly revenue", "mode": "fast"})
    res = r.json()["results"]
    assert res and all(x["uri"] is None and x["label"].startswith("Files · ") and x["source_name"] == "seed"
                       for x in res)
    assert "file:" not in r.text
    ex = await world["http"].post("/v1/extract", json={"doc_ids": [world["docs"]["public"]]})
    assert ex.json()["results"][0]["uri"] is None


async def test_unsupported_answer_has_no_citations(world):
    http = world["http"]
    sid = await new_session(http)
    run = await ask(http, sid, "UNSUPPORTED-QUESTION: what is the CEO's shoe size?")
    ans = run["output"]["answer"]
    assert "[S" not in ans and "Support:" not in ans and ans.startswith("I could not find anything")
    assert run["basis"]["answer"]["citations"] == [] and run["basis"]["answer"]["confidence"] == "low"
    sup = await ask(http, await new_session(http), "What was quarterly revenue?")  # supported answers still cite
    assert len(sup["basis"]["answer"]["citations"]) == 2


# ---------------------------------------------------------------- item 10: onboarding


async def test_onboarding_state_and_per_user_dismissal(tenant_factory, stack):
    t = await tenant_factory("alice@acme.test", ["eng"])
    h = {"Authorization": f"Bearer {t['api_key']}"}
    async with httpx.AsyncClient(base_url=stack["api"], headers=h, timeout=30) as http:
        o = (await http.get("/v1/tenant/onboarding")).json()
        assert o == {"has_connector": False, "has_documents": False, "first_sync_status": "none", "members": 1,
                     "role": "admin", "dismissed": False, "has_asked": False, "documents": 0, "readable_documents": 0,
                     "sample_titles": []}
        from ._retrieval_seed import purge_tenant_index, seed_connector, seed_doc
        cid = await seed_connector(t["tenant_id"])
        await seed_doc(t["tenant_id"], cid, "plan.md", "Project plan", "The plan.", ["public"])
        await seed_doc(t["tenant_id"], cid, "eng.md", "Engineering notes", "Notes.", ["group:eng"])
        async with db.tenant_conn(t["tenant_id"]) as conn:
            await conn.execute("INSERT INTO sync_run (tenant_id, connector_id, workflow_id, status) "
                               "VALUES (%s, %s, 'w', 'running')", (t["tenant_id"], cid))
        u = (await http.post("/v1/tenant/users", json={"email": "bob@acme.test"})).json()
        o = (await http.get("/v1/tenant/onboarding")).json()
        assert o["has_connector"] and o["has_documents"] and o["documents"] == 2 and o["members"] == 2
        assert o["first_sync_status"] == "running" and set(o["sample_titles"]) == {"Project plan", "Engineering notes"}
        async with httpx.AsyncClient(base_url=stack["api"], timeout=30,
                                     headers={"Authorization": f"Bearer {u['api_key']}"}) as bob:
            b = (await bob.get("/v1/tenant/onboarding")).json()  # readable by members, sees only readable titles
            assert b["role"] == "member" and b["documents"] == 2 and b["readable_documents"] == 1 \
                and b["sample_titles"] == ["Project plan"]
            assert (await bob.post("/v1/tenant/onboarding/dismiss")).status_code == 204
            assert (await bob.get("/v1/tenant/onboarding")).json()["dismissed"] is True
        assert (await http.get("/v1/tenant/onboarding")).json()["dismissed"] is False  # per user
        assert (await http.get("/v1/tenant/onboarding")).json()["dismissed"] is False
        await purge_tenant_index(t["tenant_id"])
