"""Access log and service accounts. Real Postgres, in-process app."""
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest

from agentsearch import audit, db
from agentsearch.api.app import create_app
from agentsearch.cli import bootstrap
from agentsearch.config import settings
from agentsearch.llm import budget
from agentsearch.workflows import audit_retention

from ._retrieval_seed import purge_tenant_index, seed_connector, seed_doc

pytestmark = pytest.mark.integration


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        yield c
    await audit.drain()


@pytest.fixture
async def world(http, tenant_factory):
    """A tenant with an admin (group eng) and a member (no groups); a second tenant for isolation."""
    admin = await tenant_factory("boss@acme.test", ["eng"])
    member = await bootstrap(admin["tenant"], "emp@acme.test", [])
    other = await tenant_factory("boss@other.test", [])
    yield {"http": http, "admin": bearer(admin["api_key"]), "member": bearer(member["api_key"]),
           "tid": admin["tenant_id"], "admin_id": admin["user_id"], "member_id": member["user_id"],
           "workspace": admin["tenant"], "other": bearer(other["api_key"]), "other_tid": other["tenant_id"]}
    await purge_tenant_index(admin["tenant_id"])


async def log_rows(tid, **where):
    await audit.drain()
    sql = "SELECT * FROM access_log WHERE tenant_id = %s" + "".join(f" AND {k} = %s" for k in where) + " ORDER BY id"
    async with db.system_conn() as conn:
        return await (await conn.execute(sql, (tid, *where.values()))).fetchall()


async def put_log(tid, user_id, action="search", at=None, doc_ids=(), query=None, kind="human", **kw):
    async with db.system_conn() as conn:
        r = await (await conn.execute(
            "INSERT INTO access_log (tenant_id, actor_user_id, actor_kind, action, query, doc_ids, at, request_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (tid, user_id, kind, action, query, list(doc_ids), at or datetime.now(UTC), kw.get("request_id")))
        ).fetchone()
    return r["id"]


async def seed_docs(w):
    cid = await seed_connector(w["tid"])
    pub = await seed_doc(w["tid"], cid, "pub.md", "Zephyr public memo", "Zephyr quarterly revenue public summary.",
                         ["public"])
    sec = await seed_doc(w["tid"], cid, "sec.md", "Zephyr secret memo", "Zephyr quarterly revenue secret numbers.",
                         ["group:eng"])
    # index still says public, Postgres (the authority) says eng only: dropped at the authoritative check
    lag = await seed_doc(w["tid"], cid, "lag.md", "Zephyr lagging memo", "Zephyr quarterly revenue lagging numbers.",
                         ["group:eng"], index_acl=["public"])
    return {"pub": pub, "sec": sec, "lag": lag}


async def new_service(w, **body):
    body = {"name": f"bot-{uuid.uuid4().hex[:6]}", "scopes": ["search"], **body}
    r = await w["http"].post("/v1/tenant/service-accounts", headers=w["admin"], json=body)
    assert r.status_code == 201, r.text
    return {**r.json(), "name": body["name"], "h": bearer(r.json()["api_key"])}


# ------------------------------------------------------------------ request id


async def test_request_id_header(http):
    r = await http.get("/healthz")
    assert len(r.headers["x-request-id"]) == 32
    r = await http.get("/healthz", headers={"X-Request-Id": "trace-1234_ab.c:9"})
    assert r.headers["x-request-id"] == "trace-1234_ab.c:9"
    for bad in ("has spaces in it", "x" * 129, "semi;colon", "aéb"):
        try:
            r = await http.get("/healthz", headers={"X-Request-Id": bad})
        except (UnicodeEncodeError, httpx.InvalidURL):
            continue
        assert r.headers["x-request-id"] != bad and len(r.headers["x-request-id"]) == 32
    assert "x-request-id" in (await http.get("/v1/me")).headers  # 401 envelope
    assert "x-request-id" in (await http.get("/nope")).headers  # 404 envelope


# ------------------------------------------------------------------ audit rows


async def test_search_and_extract_write_rows_after_the_acl_check(world):
    w, http = world, world["http"]
    docs = await seed_docs(w)
    me = (await http.get("/v1/keys", headers=w["member"])).json()[0]
    r = await http.post("/v1/search", headers={**w["member"], "X-Request-Id": "req-search-0001"},
                        json={"objective": "Zephyr quarterly revenue", "mode": "fast"})
    assert r.status_code == 200
    returned = [x["doc_id"] for x in r.json()["results"]]
    assert returned == [docs["pub"]]
    (row,) = await log_rows(w["tid"], action="search")
    assert row["doc_ids"] == [docs["pub"]] and row["denied_count"] == 1  # the lagging doc was dropped, not logged
    assert str(row["actor_user_id"]) == w["member_id"] and row["actor_kind"] == "human"
    assert str(row["key_id"]) == me["id"] and row["request_id"] == "req-search-0001"
    assert row["query"] == "Zephyr quarterly revenue"
    r = await http.post("/v1/extract", headers=w["member"], json={
        "doc_ids": [docs["pub"], docs["sec"]], "objective": "revenue numbers"})
    assert [x["status"] for x in r.json()["results"]] == ["ok", "not_found"]
    (row,) = await log_rows(w["tid"], action="extract")
    assert row["doc_ids"] == [docs["pub"]] and row["denied_count"] == 1 and row["query"] == "revenue numbers"
    assert row["request_id"] == r.headers["x-request-id"]
    # the admin (eng) sees all three in a search
    await http.post("/v1/search", headers=w["admin"], json={"objective": "Zephyr quarterly revenue", "mode": "fast"})
    last = (await log_rows(w["tid"], actor_user_id=w["admin_id"]))[-1]
    assert set(last["doc_ids"]) == set(docs.values()) and last["denied_count"] == 0


async def test_run_reads_write_rows_with_only_the_documents_returned(world):
    w, http = world, world["http"]
    docs = await seed_docs(w)
    rid, sid = str(uuid.uuid4()), uuid.uuid4()
    basis = {"answer": {"citations": [{"sid": "S1", "doc_id": docs["pub"], "doc_version": 1},
                                      {"sid": "S2", "doc_id": docs["sec"], "doc_version": 1}],
                        "reasoning": "", "confidence": "high"}}
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO chat_session (id, tenant_id, user_id) VALUES (%s, %s, %s)",
                           (sid, w["tid"], w["member_id"]))
        await conn.execute(
            "INSERT INTO run (id, tenant_id, user_id, kind, session_id, tier, status, input, output, basis, finished_at) "
            "VALUES (%s, %s, %s, 'chat', %s, 'lite', 'completed', %s, %s, %s, now())",
            (rid, w["tid"], w["member_id"], sid, json.dumps({"message": "q"}),
             json.dumps({"answer": "x [S1] [S2]"}), json.dumps(basis)))
        for seq, (typ, data) in enumerate([("source", {"sid": "S1", "doc_id": docs["pub"]}),
                                           ("source", {"sid": "S2", "doc_id": docs["sec"]}),
                                           ("final", {"status": "completed", "output": {"answer": "x"},
                                                      "basis": basis})], 1):
            await conn.execute("INSERT INTO run_event (tenant_id, run_id, seq, type, data) VALUES (%s,%s,%s,%s,%s)",
                               (w["tid"], rid, seq, typ, json.dumps(data)))
    r = await http.get(f"/v1/runs/{rid}", headers=w["member"])
    assert r.status_code == 200
    (row,) = await log_rows(w["tid"], action="run_read")
    assert str(row["run_id"]) == rid and row["doc_ids"] == [docs["pub"]] and row["denied_count"] == 1
    assert row["request_id"] == r.headers["x-request-id"]
    from sse_starlette.sse import AppStatus
    AppStatus.should_exit = False  # an earlier test's uvicorn shutdown sets this process-wide flag, ending streams
    # sse_starlette also finds a stopped uvicorn server through the SIGTERM handler an earlier test left behind
    # (its should_exit stays True); whether that ends this stream first is a scheduling race, so switch it off here.
    drain = AppStatus.enable_automatic_graceful_drain
    AppStatus.enable_automatic_graceful_drain = False
    try:
        r = await http.get(f"/v1/runs/{rid}/events", headers=w["member"])
    finally:
        AppStatus.enable_automatic_graceful_drain = drain
    assert r.status_code == 200 and "event: final" in r.text
    rows = await log_rows(w["tid"], action="run_read")
    assert len(rows) == 2 and rows[1]["doc_ids"] == [docs["pub"]] and rows[1]["denied_count"] == 1
    assert (await http.get(f"/v1/chat/sessions/{sid}", headers=w["member"])).status_code == 200
    rows = await log_rows(w["tid"], action="run_read")
    assert len(rows) == 3 and rows[2]["doc_ids"] == [docs["pub"]]
    # someone else's run is a 404 and leaves no row
    assert (await http.get(f"/v1/runs/{rid}", headers=w["admin"])).status_code == 404
    assert len(await log_rows(w["tid"], action="run_read")) == 3


async def test_run_completion_row_is_written_once(world):
    w = world
    docs = await seed_docs(w)
    rid, kid = uuid.uuid4(), uuid.uuid4()
    basis = {"answer": {"citations": [{"sid": "S1", "doc_id": docs["pub"], "doc_version": 1}]}}
    async with db.system_conn() as conn:
        await conn.execute(
            "INSERT INTO run (id, tenant_id, user_id, kind, tier, status, input, basis, key_id, request_id, "
            "finished_at) VALUES (%s, %s, %s, 'research', 'lite', 'completed', %s, %s, %s, 'req-run-1', now())",
            (rid, w["tid"], w["member_id"], json.dumps({"input": {"q": "who"}}), json.dumps(basis), kid))
        await conn.execute("INSERT INTO run_retrieval VALUES (%s, %s, 'c1', 'candidate', %s, 1), "
                           "(%s, %s, 'c2', 'candidate', %s, 1)", (w["tid"], rid, docs["pub"], w["tid"], rid, docs["sec"]))
    assert await audit.log_run_completion(w["tid"], rid) is True
    assert await audit.log_run_completion(w["tid"], rid) is True  # retry: no duplicate
    (row,) = await log_rows(w["tid"], action="research")
    assert set(row["doc_ids"]) == {docs["pub"], docs["sec"]} and row["key_id"] == kid
    assert row["request_id"] == "req-run-1" and row["query"] == '{"q": "who"}' and str(row["run_id"]) == str(rid)
    async with db.system_conn() as conn:  # failed runs are not logged
        await conn.execute("UPDATE run SET status = 'failed' WHERE id = %s", (rid,))
        await conn.execute("DELETE FROM access_log WHERE run_id = %s", (rid,))
    assert await audit.log_run_completion(w["tid"], rid) is False
    assert await log_rows(w["tid"], action="research") == []


async def test_audit_failures_never_fail_the_request(world, monkeypatch, caplog):
    w = world
    calls = []

    async def boom(row):
        calls.append(row)
        raise RuntimeError("db down")

    monkeypatch.setattr(audit, "insert", boom)
    before = audit.write_failures
    with caplog.at_level(logging.ERROR, logger="agentsearch.audit"):
        r = await w["http"].post("/v1/extract", headers=w["member"], json={"doc_ids": ["nope"]})
        assert r.status_code == 200
        await audit.drain()
    assert len(calls) == 2 and audit.write_failures == before + 1  # one retry, then given up
    assert any("audit_write_failed" in m and "extract" in m for m in caplog.messages)  # the row is recoverable


# ------------------------------------------------------------------ audit API


async def test_audit_filters_pagination_and_titles(world):
    w, http = world, world["http"]
    docs = await seed_docs(w)
    now = datetime.now(UTC)
    ids = []
    for i in range(7):
        ids.append(await put_log(
            w["tid"], w["admin_id"] if i % 2 == 0 else w["member_id"], "search" if i < 4 else "extract",
            at=now - timedelta(hours=10 - i), doc_ids=[docs["pub"]] if i < 3 else [docs["sec"], docs["pub"]],
            query=f"q{i}", request_id=f"r{i}"))
    r = await http.get("/v1/tenant/audit?limit=3", headers=w["admin"])
    assert r.status_code == 200
    page = r.json()
    assert set(page) == {"items", "next_cursor"} and [x["id"] for x in page["items"]] == ids[::-1][:3]
    top = page["items"][0]
    assert set(top) == {"id", "at", "actor_user_id", "actor_email", "actor_label", "actor_kind", "key_id", "action", "query", "run_id",
                        "doc_ids", "documents", "denied_count", "request_id", "seq", "target_type", "target_id",
                        "details", "redacted_at", "entry_hash"}
    assert top["actor_email"] == "boss@acme.test" and top["query"] == "q6" and top["request_id"] == "r6"
    assert {d["title"] for d in top["documents"]} == {"Zephyr secret memo", "Zephyr public memo"}
    seen, cur = [], None
    while True:
        r = await http.get("/v1/tenant/audit", headers=w["admin"], params={"limit": 3, **({"cursor": cur} if cur else {})})
        seen += [x["id"] for x in r.json()["items"]]
        cur = r.json()["next_cursor"]
        if not cur:
            break
    assert seen == ids[::-1]  # every row exactly once, newest first
    q = lambda **p: http.get("/v1/tenant/audit", headers=w["admin"], params={"limit": 100, **p})
    assert [x["id"] for x in (await q(user_id=w["member_id"])).json()["items"]] == [ids[5], ids[3], ids[1]]
    assert {x["action"] for x in (await q(action="extract")).json()["items"]} == {"extract"}
    assert len((await q(action="extract")).json()["items"]) == 3
    assert len((await q(doc_id=docs["sec"])).json()["items"]) == 4
    assert len((await q(doc_id=docs["sec"], action="search")).json()["items"]) == 1
    since = (now - timedelta(hours=8, minutes=30)).isoformat()
    until = (now - timedelta(hours=5, minutes=30)).isoformat()
    assert [x["query"] for x in (await q(since=since, until=until)).json()["items"]] == ["q4", "q3", "q2"]
    assert (await q(user_id=str(uuid.uuid4()))).json() == {"items": [], "next_cursor": None}
    bad = await http.get("/v1/tenant/audit?cursor=!!!", headers=w["admin"])
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_cursor"
    assert (await http.get("/v1/tenant/audit?limit=0", headers=w["admin"])).status_code == 422
    assert (await http.get("/v1/tenant/audit?action=bogus", headers=w["admin"])).status_code == 422


async def test_audit_csv(world):
    w, http = world, world["http"]
    docs = await seed_docs(w)
    await put_log(w["tid"], w["member_id"], "search", doc_ids=[docs["pub"]], query='=HYPERLINK("http://x","y"), "q"')
    await put_log(w["tid"], w["admin_id"], "extract", doc_ids=[docs["sec"]], query="plain")
    r = await http.get("/v1/tenant/audit.csv", headers=w["admin"])
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    import csv
    import io
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0] == ["id", "at", "actor_user_id", "actor_email", "actor_label", "actor_kind", "key_id", "action", "query", "run_id",
                       "doc_ids", "doc_titles", "denied_count", "request_id", "seq", "target_type", "target_id",
                       "details", "redacted_at", "entry_hash"]
    assert len(rows) == 3 and rows[1][7] == "extract" and rows[1][11] == "Zephyr secret memo"
    assert rows[2][8] == '\'=HYPERLINK("http://x","y"), "q"'  # formula neutralised, quoting round-trips
    r = await http.get("/v1/tenant/audit.csv", headers=w["admin"], params={"action": "search"})
    assert len(list(csv.reader(io.StringIO(r.text)))) == 2
    r = await http.get("/v1/tenant/audit.csv", headers=w["admin"], params={"user_id": w["admin_id"], "limit": 1})
    assert len(list(csv.reader(io.StringIO(r.text)))) == 2


async def test_audit_is_admin_only_and_tenant_isolated(world):
    w, http = world, world["http"]
    docs = await seed_docs(w)
    await put_log(w["tid"], w["admin_id"], doc_ids=[docs["pub"]], query="mine")
    for path in ("/v1/tenant/audit", "/v1/tenant/audit.csv"):
        r = await http.get(path, headers=w["member"])
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
        assert (await http.get(path)).status_code == 401
        other = await http.get(path, headers=w["other"])  # another tenant's admin: sees nothing of ours
        assert other.status_code == 200 and "mine" not in other.text
    # only its own admin events (the CSV downloads above), nothing of ours
    assert {i["action"] for i in (await http.get("/v1/tenant/audit", headers=w["other"])).json()["items"]} \
        <= {"audit_exported"}
    assert (await http.get("/v1/tenant/audit", headers=w["other"], params={"doc_id": docs["pub"]})).json()["items"] == []
    assert (await http.get("/v1/tenant/audit", headers=w["other"],
                           params={"user_id": w["admin_id"]})).json()["items"] == []
    # the other tenant's own activity is logged under its tenant only
    await http.post("/v1/extract", headers=w["other"], json={"doc_ids": ["x"]})
    access = {"extract", "search", "chat", "research", "document_read"}  # the CSV downloads above are admin events
    assert [r["action"] for r in await log_rows(w["other_tid"]) if r["action"] in access] == ["extract"]
    assert len([r for r in await log_rows(w["tid"]) if r["action"] in access]) == 1


async def test_access_log_is_append_only_for_the_app_role(world):
    w = world
    rid = await put_log(w["tid"], w["admin_id"], query="keep me")
    for sql in ("UPDATE access_log SET query = 'tampered' WHERE id = %s", "DELETE FROM access_log WHERE id = %s"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            async with db.tenant_conn(w["tid"]) as conn:
                await conn.execute(sql, (rid,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        async with db.tenant_conn(w["tid"]) as conn:
            await conn.execute("TRUNCATE access_log")
    async with db.tenant_conn(w["tid"]) as conn:  # SELECT and INSERT work; RLS hides other tenants' rows
        assert (await (await conn.execute("SELECT query FROM access_log WHERE id = %s", (rid,))).fetchone())["query"] == "keep me"
        await put_log(w["other_tid"], w["admin_id"], query="theirs")
        assert (await (await conn.execute("SELECT count(*) AS n FROM access_log")).fetchone())["n"] == 1
    with pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.CheckViolation)):
        async with db.tenant_conn(w["tid"]) as conn:  # cannot write into another tenant either (RLS WITH CHECK)
            await conn.execute("INSERT INTO access_log (tenant_id, actor_user_id, actor_kind, action) "
                               "VALUES (%s, %s, 'human', 'search')", (w["other_tid"], w["admin_id"]))
    assert [r["query"] for r in await log_rows(w["tid"])] == ["keep me"]


# ------------------------------------------------------------------ retention


async def test_retention_activity_deletes_old_rows(world, monkeypatch):
    w = world
    now = datetime.now(UTC)
    old = [await put_log(w["tid"], w["admin_id"], at=now - timedelta(days=400 + i), query="old") for i in range(3)]
    mid = await put_log(w["tid"], w["admin_id"], at=now - timedelta(days=30), query="mid")
    new = await put_log(w["tid"], w["admin_id"], at=now, query="new")
    other_old = await put_log(w["other_tid"], w["admin_id"], at=now - timedelta(days=999), query="other")
    monkeypatch.setattr(settings(), "audit_retention_days", 365)
    assert await audit_retention.purge_access_log() >= 4  # at least our three and the other tenant's
    left = {r["id"] for r in await log_rows(w["tid"])}
    assert left == {mid, new} and not left & set(old)
    assert await log_rows(w["other_tid"]) == [] and other_old
    assert await audit_retention.purge_access_log(retention_days=7) >= 1  # explicit window wins
    assert {r["id"] for r in await log_rows(w["tid"])} == {new}


async def test_retention_is_scheduled_daily_through_the_worker_pattern():
    from agentsearch.tasks import schedules
    from agentsearch.tasks.worker import collect
    from agentsearch.workflows.worker import MODULES

    assert "agentsearch.workflows.audit_retention" in MODULES
    kinds, startup = collect(MODULES)
    assert kinds["audit_retention"].run is audit_retention.run_purge
    assert audit_retention.ensure_schedule in startup
    sid = f"test-audit-retention-{uuid.uuid4().hex[:8]}"
    try:
        await audit_retention.ensure_schedule(sid)
        await audit_retention.ensure_schedule(sid, cron="5 4 * * *")  # idempotent: replaces
        async with db.system_conn() as conn:
            d = await schedules.get(conn, sid)
        assert (d["next_fire_at"].hour, d["next_fire_at"].minute) == (4, 5)  # the replacement took effect
        assert d["kind"] == "audit_retention" and d["cron"] == "5 4 * * *"
    finally:
        async with db.system_conn() as conn:
            await schedules.delete(conn, sid)


# ------------------------------------------------------------------ service accounts


async def test_create_list_me_and_never_admin(world):
    w, http = world, world["http"]
    sa = await new_service(w, groups=["eng", "ops"], scopes=["search", "chat", "search"], monthly_budget_usd=2.5,
                           display_name="Docs bot")
    assert set(sa) >= {"user_id", "email", "key_id", "api_key", "scopes"}
    assert sa["email"] == f"{sa['name']}@service.{w['workspace']}" and sa["scopes"] == ["chat", "search"]
    me = (await http.get("/v1/me", headers=sa["h"])).json()
    assert me["kind"] == "service" and me["role"] == "member" and me["scopes"] == ["chat", "search"]
    assert me["email"] == sa["email"] and "group:eng" in me["principals"]
    human = (await http.get("/v1/me", headers=w["admin"])).json()
    assert human["kind"] == "human" and human["scopes"] == ["*"]
    r = await http.get("/v1/tenant/service-accounts", headers=w["admin"])
    (acct,) = r.json()
    assert set(acct) == {"id", "name", "email", "display_name", "groups", "scopes", "monthly_budget_usd",
                         "spent_usd_this_month", "created_at", "last_used_at", "keys"}
    assert acct["id"] == sa["user_id"] and acct["groups"] == ["eng", "ops"] and acct["display_name"] == "Docs bot"
    assert acct["monthly_budget_usd"] == 2.5 and acct["spent_usd_this_month"] == 0
    (key,) = acct["keys"]
    assert set(key) == {"id", "prefix", "label", "scopes", "created_at", "last_used_at", "revoked_at"}
    assert key["id"] == sa["key_id"] and key["scopes"] == ["chat", "search"] and sa["api_key"].startswith(key["prefix"])
    # never admin: not through the API, not in the database
    assert (await http.patch(f"/v1/tenant/users/{sa['user_id']}", headers=w["admin"], json={"role": "admin"})
            ).status_code == 404
    with pytest.raises(psycopg.errors.CheckViolation):
        async with db.system_conn() as conn:
            await conn.execute("UPDATE app_user SET role = 'admin' WHERE id = %s", (sa["user_id"],))
    users = (await http.get("/v1/tenant/users", headers=w["admin"])).json()
    assert {u["email"] for u in users} == {"boss@acme.test", "emp@acme.test"}  # listed separately
    # validation and conflicts
    dup = await http.post("/v1/tenant/service-accounts", headers=w["admin"], json={"name": sa["name"]})
    assert dup.status_code == 409
    for bad in ("Bad Name", "a", "-x-", "x@y"):
        r = await http.post("/v1/tenant/service-accounts", headers=w["admin"], json={"name": bad})
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_name", bad
    r = await http.post("/v1/tenant/service-accounts", headers=w["admin"], json={"name": "okname", "scopes": ["root"]})
    assert r.status_code == 422
    r = await http.post("/v1/tenant/service-accounts", headers=w["admin"], json={"name": "okname", "scopes": []})
    assert r.status_code == 422
    r = await http.post("/v1/tenant/service-accounts", headers=w["admin"], json={"name": "defaults"})
    assert r.status_code == 201 and r.json()["scopes"] == ["extract", "search"]
    assert (await http.post("/v1/tenant/service-accounts", headers=w["member"], json={"name": "zz"})).status_code == 403
    assert (await http.get("/v1/tenant/service-accounts", headers=w["member"])).status_code == 403


async def test_scopes_are_enforced_and_search_only_cannot_use_research_or_chat(world):
    w, http = world, world["http"]
    docs = await seed_docs(w)
    sa = await new_service(w, scopes=["search"], groups=["eng"])
    h = sa["h"]
    r = await http.post("/v1/search", headers=h, json={"objective": "Zephyr quarterly revenue", "mode": "fast"})
    assert r.status_code == 200 and {x["doc_id"] for x in r.json()["results"]} == set(docs.values())  # group eng
    (row,) = [x for x in await log_rows(w["tid"], action="search") if x["actor_kind"] == "service"]
    assert str(row["actor_user_id"]) == sa["user_id"] and str(row["key_id"]) == sa["key_id"]
    sch = {"type": "object", "properties": {"a": {"type": "string"}}}
    sid = (await http.post("/v1/chat/sessions", headers=w["admin"])).json()["id"]
    denied = [
        await http.post("/v1/research", headers=h, json={"input": "x", "output_schema": sch, "tier": "lite"}),
        await http.post("/v1/chat/sessions", headers=h),
        await http.get(f"/v1/chat/sessions/{sid}", headers=h),
        await http.post(f"/v1/chat/sessions/{sid}/messages", headers=h, json={"message": "hi", "tier": "lite"}),
        await http.post("/v1/extract", headers=h, json={"doc_ids": [docs["pub"]]}),
        await http.get("/v1/monitors", headers=h),
        await http.post("/v1/monitors", headers=h, json={"query": "x"}),
        await http.get(f"/v1/runs/{uuid.uuid4()}", headers=h),
        await http.get(f"/v1/runs/{uuid.uuid4()}/events", headers=h),
        await http.post(f"/v1/runs/{uuid.uuid4()}/cancel", headers=h),
        await http.get("/v1/connectors", headers=h),
    ]
    for resp in denied:
        assert resp.status_code == 403, resp.request.url
        err = resp.json()["error"]
        assert err["code"] == "insufficient_scope" and "details" in err and err["details"]["granted"] == ["search"]
    # allowed without a scope: own identity and budget
    assert (await http.get("/v1/me", headers=h)).status_code == 200
    assert (await http.get("/v1/budget", headers=h)).status_code == 200
    # a broader key works where its scope says so
    wide = await new_service(w, scopes=["extract", "connectors:read", "monitors"])
    assert (await http.post("/v1/extract", headers=wide["h"], json={"doc_ids": [docs["pub"]]})).status_code == 200
    assert (await http.get("/v1/connectors", headers=wide["h"])).status_code == 200
    assert (await http.get("/v1/monitors", headers=wide["h"])).status_code == 200
    assert (await http.post("/v1/search", headers=wide["h"], json={"objective": "x"})).status_code == 403
    star = await new_service(w, scopes=["*"])
    assert (await http.post("/v1/search", headers=star["h"], json={"objective": "x", "mode": "fast"})).status_code == 200
    assert (await http.post("/v1/chat/sessions", headers=star["h"])).status_code == 201
    # human keys keep '*'
    assert (await http.post("/v1/chat/sessions", headers=w["member"])).status_code == 201


async def test_every_route_enforces_scopes_or_is_deliberately_open(world):
    """A key whose scopes match nothing is refused (403) by every route except the few open ones, so a new route
    cannot ship without picking a scope: add it to `open_ok` only on purpose."""
    w, http = world, world["http"]
    sa = await new_service(w, scopes=["search"])
    async with db.system_conn() as conn:
        await conn.execute("UPDATE api_key SET scopes = '{nothing}' WHERE user_id = %s", (sa["user_id"],))
    open_ok = {"/v1", "/llms.txt", "/healthz", "/v1/me", "/v1/budget", "/v1/signup", "/v1/signup/config",
               "/v1/auth/oidc/start", "/v1/auth/oidc/callback",  # unauthenticated SSO browser redirects
               "/v1/auth/google/start", "/v1/auth/google/choose",  # Google sign-in: pre-session, same as OIDC
               "/v1/connectors/oauth/callback",  # connect browser redirect: the single-use state is the credential
               "/v1/handoffs/{token}", "/v1/handoffs/{token}/complete",  # public handoff: the hof_ token is it
               "/v1/auth/session"}  # POST: browser sign-in with a key (the key is the credential); GET: own session
    spec = (await http.get("/openapi.json")).json()
    checked = 0
    for path, ops in spec["paths"].items():
        if path in open_ok or path.startswith("/v1/operator"):
            continue
        for method in ops:
            url = path.replace("{", "").replace("}", "")  # path params: any value; the gate runs first
            for name in ("run_id", "session_id", "connector_id", "monitor_id", "key_id", "account_id", "user_id"):
                url = url.replace(name, str(uuid.uuid4()))
            r = await http.request(method.upper(), url, headers=sa["h"], json={})
            assert r.status_code == 403, (method, path, r.status_code, r.text[:200])
            checked += 1
    assert checked > 25


async def test_service_accounts_cannot_use_tenant_or_key_apis(world):
    w, http = world, world["http"]
    sa = await new_service(w, scopes=["*"])
    h = sa["h"]
    calls = [("GET", "/v1/tenant"), ("GET", "/v1/tenant/users"), ("POST", "/v1/tenant/users"),
             ("GET", "/v1/tenant/audit"), ("GET", "/v1/tenant/audit.csv"), ("GET", "/v1/tenant/service-accounts"),
             ("POST", "/v1/tenant/service-accounts"), ("POST", f"/v1/tenant/service-accounts/{sa['user_id']}/keys"),
             ("DELETE", f"/v1/tenant/service-accounts/{sa['user_id']}"),
             ("GET", "/v1/keys"), ("POST", "/v1/keys"), ("DELETE", f"/v1/keys/{sa['key_id']}"),
             ("GET", "/v1/admin/health"),
             ("POST", "/v1/connectors"), ("DELETE", f"/v1/connectors/{uuid.uuid4()}")]
    for method, path in calls:
        r = await http.request(method, path, headers=h, json={} if method != "GET" else None)
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden", (method, path, r.text)
    # even with '*' the key still works as a key afterwards
    assert (await http.get("/v1/me", headers=h)).status_code == 200


async def test_budget_cap_returns_402_and_is_created_lazily_each_month(world):
    w, http = world, world["http"]
    sa = await new_service(w, scopes=["research", "chat"], monthly_budget_usd=0.04)  # below the lite max of 0.05
    h, uid = sa["h"], sa["user_id"]
    b = (await http.get("/v1/budget", headers=h)).json()
    assert b["effective"]["scope"] == f"user:{uid}" and b["effective"]["limit_usd"] == 0.04
    assert b["affordable_tiers"] == []
    sch = {"type": "object", "properties": {"a": {"type": "string"}}}
    r = await http.post("/v1/research", headers=h, json={"input": "x", "output_schema": sch, "tier": "lite"})
    assert r.status_code == 402 and r.json()["error"]["code"] == "budget_exhausted"
    assert r.json()["error"]["details"] == {"scope": f"user:{uid}", "remaining_usd": 0.04, "required_usd": 0.05}
    sid = (await http.post("/v1/chat/sessions", headers=h)).json()["id"]
    r = await http.post(f"/v1/chat/sessions/{sid}/messages", headers=h, json={"message": "hi", "tier": "lite"})
    assert r.status_code == 402 and r.json()["error"]["scope"] == f"user:{uid}"
    # the tenant is unaffected
    assert (await http.get("/v1/budget", headers=w["admin"])).json()["effective"]["scope"] == "tenant"
    # raising the cap takes effect now; clearing it removes the user scope
    r = await http.patch(f"/v1/tenant/service-accounts/{uid}", headers=w["admin"], json={"monthly_budget_usd": 0.30})
    assert r.status_code == 200 and r.json()["monthly_budget_usd"] == 0.30
    assert (await http.get("/v1/budget", headers=h)).json()["affordable_tiers"] == ["lite", "base"]
    # lazily materialised from app_user.monthly_budget_usd for any month a run reserves in
    for period in (budget.current_period(), "2031-01"):
        res = await budget.reserve(uuid.uuid4(), w["tid"], uid, "lite", period=period)
        async with db.tenant_conn(w["tid"]) as conn:
            row = await (await conn.execute("SELECT limit_usd, reserved_usd FROM budget WHERE scope = %s AND period = %s",
                                            (f"user:{uid}", period))).fetchone()
        assert float(row["limit_usd"]) == 0.30 and float(row["reserved_usd"]) == 0.05 and res["amount_usd"] == 0.05
    r = await http.patch(f"/v1/tenant/service-accounts/{uid}", headers=w["admin"], json={"monthly_budget_usd": None})
    assert r.json()["monthly_budget_usd"] is None
    b = (await http.get("/v1/budget", headers=h)).json()
    assert b["effective"]["scope"] == "tenant"  # the reservation made above keeps its row; the limit is lifted


async def test_delete_revokes_keys_at_once(world):
    w, http = world, world["http"]
    sa = await new_service(w, scopes=["*"], groups=["eng"])
    second = (await http.post(f"/v1/tenant/service-accounts/{sa['user_id']}/keys", headers=w["admin"], json={})).json()
    for k in (sa["api_key"], second["api_key"]):
        assert (await http.get("/v1/me", headers=bearer(k))).status_code == 200
    r = await http.delete(f"/v1/tenant/service-accounts/{sa['user_id']}", headers=w["admin"])
    assert r.status_code == 204
    for k in (sa["api_key"], second["api_key"]):
        r = await http.get("/v1/me", headers=bearer(k))
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
    assert (await http.get("/v1/tenant/service-accounts", headers=w["admin"])).json() == []
    async with db.system_conn() as conn:
        n = await (await conn.execute("SELECT (SELECT count(*) FROM api_key WHERE user_id = %s) AS k, "
                                      "(SELECT count(*) FROM group_membership WHERE user_email = %s) AS g",
                                      (sa["user_id"], sa["email"]))).fetchone()
    assert n == {"k": 0, "g": 0}
    assert (await http.delete(f"/v1/tenant/service-accounts/{sa['user_id']}", headers=w["admin"])).status_code == 404
    # a human is not a service account, and the other way round
    assert (await http.delete(f"/v1/tenant/service-accounts/{w['member_id']}", headers=w["admin"])).status_code == 404
    sa2 = await new_service(w)
    assert (await http.delete(f"/v1/tenant/users/{sa2['user_id']}", headers=w["admin"])).status_code == 404
    # another tenant's admin cannot touch it
    assert (await http.delete(f"/v1/tenant/service-accounts/{sa2['user_id']}", headers=w["other"])).status_code == 404
    assert (await http.get("/v1/me", headers=sa2["h"])).status_code == 200


async def test_key_rotation(world):
    w, http = world, world["http"]
    sa = await new_service(w, scopes=["search", "extract"])
    uid = sa["user_id"]
    r = await http.post(f"/v1/tenant/service-accounts/{uid}/keys", headers=w["admin"], json={"label": "rot-1"})
    assert r.status_code == 201
    new = r.json()
    assert set(new) == {"id", "user_id", "api_key", "prefix", "scopes"} and new["user_id"] == uid
    assert new["scopes"] == ["extract", "search"] and new["api_key"].startswith(new["prefix"])
    assert new["api_key"] != sa["api_key"]
    # zero-downtime: both work until the old one is revoked by an admin through /v1/keys
    for k in (sa["api_key"], new["api_key"]):
        assert (await http.get("/v1/me", headers=bearer(k))).status_code == 200
    r = await http.delete(f"/v1/keys/{sa['key_id']}", headers=w["admin"], params={"user_id": uid})
    assert r.status_code == 204
    assert (await http.get("/v1/me", headers=sa["h"])).status_code == 401
    assert (await http.get("/v1/me", headers=bearer(new["api_key"]))).status_code == 200
    keys = (await http.get("/v1/keys", headers=w["admin"], params={"user_id": uid})).json()
    assert {k["id"]: k["revoked_at"] is not None for k in keys} == {sa["key_id"]: True, new["id"]: False}
    assert all(k["scopes"] == ["extract", "search"] for k in keys)
    # a member cannot revoke it, and plain POST /v1/keys will not mint service keys (it would have '*')
    assert (await http.delete(f"/v1/keys/{new['id']}", headers=w["member"], params={"user_id": uid})).status_code == 403
    r = await http.post("/v1/keys", headers=w["admin"], params={"user_id": uid}, json={})
    assert r.status_code == 400 and r.json()["error"]["code"] == "use_service_account_keys"
    assert (await http.post(f"/v1/tenant/service-accounts/{uuid.uuid4()}/keys", headers=w["admin"])).status_code == 404
    assert (await http.post(f"/v1/tenant/service-accounts/{uid}/keys", headers=w["member"])).status_code == 403


async def test_patch_groups_scopes_and_list_usage(world):
    w, http = world, world["http"]
    docs = await seed_docs(w)
    sa = await new_service(w, scopes=["search"], groups=[])
    uid, h = sa["user_id"], sa["h"]
    find = lambda: http.post("/v1/search", headers=h, json={"objective": "Zephyr quarterly revenue", "mode": "fast"})
    assert {x["doc_id"] for x in (await find()).json()["results"]} == {docs["pub"]}
    listing = (await http.get("/v1/tenant/service-accounts", headers=w["admin"])).json()[0]
    assert listing["last_used_at"] is not None and listing["keys"][0]["last_used_at"] is not None
    r = await http.patch(f"/v1/tenant/service-accounts/{uid}", headers=w["admin"],
                         json={"groups": ["eng"], "scopes": ["search", "extract"], "display_name": "Renamed"})
    assert r.status_code == 200
    body = r.json()
    assert body["groups"] == ["eng"] and body["scopes"] == ["extract", "search"] and body["display_name"] == "Renamed"
    assert body["monthly_budget_usd"] is None  # untouched
    assert {x["doc_id"] for x in (await find()).json()["results"]} == set(docs.values())  # groups apply at once
    # scopes apply to NEW keys; the existing key keeps its own
    assert (await http.post("/v1/extract", headers=h, json={"doc_ids": [docs["pub"]]})).status_code == 403
    new = (await http.post(f"/v1/tenant/service-accounts/{uid}/keys", headers=w["admin"])).json()
    assert (await http.post("/v1/extract", headers=bearer(new["api_key"]), json={"doc_ids": [docs["pub"]]})
            ).status_code == 200
    assert (await http.patch(f"/v1/tenant/service-accounts/{uuid.uuid4()}", headers=w["admin"], json={})).status_code == 404
    assert (await http.patch(f"/v1/tenant/service-accounts/{uid}", headers=w["member"], json={})).status_code == 403
    # spend comes from run costs of this UTC month
    now = datetime.now(UTC)
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    async with db.system_conn() as conn:
        for cost, at in ((0.12, now), (0.03, first + timedelta(seconds=5)), (9.0, first - timedelta(days=2))):
            await conn.execute("INSERT INTO run (tenant_id, user_id, kind, tier, status, input, cost_usd, created_at) "
                               "VALUES (%s, %s, 'research', 'lite', 'completed', '{}', %s, %s)", (w["tid"], uid, cost, at))
        await conn.execute("INSERT INTO run (tenant_id, user_id, kind, tier, status, input, cost_usd) "
                           "VALUES (%s, %s, 'research', 'lite', 'completed', '{}', 5)", (w["tid"], w["member_id"]))
    listing = (await http.get("/v1/tenant/service-accounts", headers=w["admin"])).json()[0]
    assert listing["spent_usd_this_month"] == pytest.approx(0.15) and len(listing["keys"]) == 2


# ------------------------------------------------------------------ OpenAPI


async def test_openapi_documents_the_new_routes(http):
    spec = (await http.get("/openapi.json")).json()
    paths = spec["paths"]
    ref = lambda op, code: op["responses"][str(code)]["content"]["application/json"]["schema"]["$ref"]
    for path, method, ok, codes in (
            ("/v1/tenant/audit", "get", 200, (400, 401, 403, 422)),
            ("/v1/tenant/audit.csv", "get", 200, (400, 401, 403, 422)),
            ("/v1/tenant/service-accounts", "get", 200, (401, 403, 422)),
            ("/v1/tenant/service-accounts", "post", 201, (400, 401, 403, 409, 422)),
            ("/v1/tenant/service-accounts/{account_id}", "patch", 200, (401, 403, 404, 422)),
            ("/v1/tenant/service-accounts/{account_id}", "delete", 204, (401, 403, 404)),
            ("/v1/tenant/service-accounts/{account_id}/keys", "post", 201, (401, 403, 404, 422))):
        op = paths[path][method]
        assert str(ok) in op["responses"], (path, method)
        for c in codes:
            assert ref(op, c).endswith("/ErrorResponse"), (path, method, c)
    assert paths["/v1/tenant/audit"]["get"]["responses"]["200"]["content"]["application/json"]["schema"][
        "$ref"].endswith("/AuditPage")
    assert "text/csv" in paths["/v1/tenant/audit.csv"]["get"]["responses"]["200"]["content"]
    me = spec["components"]["schemas"]["MeOut"]["properties"]
    assert {"kind", "scopes"} <= set(me)
    assert ref(paths["/v1/search"]["post"], 403).endswith("/ErrorResponse")
    assert ref(paths["/v1/research"]["post"], 403).endswith("/ErrorResponse")
    assert "ErrorResponse" in spec["components"]["schemas"]
    assert "ApiKey" in spec["components"]["securitySchemes"]
    llms = (await http.get("/llms.txt")).text
    for word in ("service account", "insufficient_scope", "connectors:read", "X-Request-Id"):
        assert word in llms, word
