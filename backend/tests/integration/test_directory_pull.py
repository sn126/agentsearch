"""Directory pull against fakes of the Google Admin SDK Directory API and Microsoft Graph: paging,
nested groups, aliases, external members, suspended accounts, reconcile on change, and coexistence with edges
from other sources. No live calls (directory scopes need an OAuth consent an administrator has to grant)."""
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from agentsearch import acl, db, identity
from agentsearch.identity.directory import sync_directory
from agentsearch.identity.directory.entra import EntraDirectory
from agentsearch.identity.directory.google import GoogleDirectory

pytestmark = pytest.mark.integration
PAGE = 2  # small pages: every list is paged


def google_fake(state: dict, seen: list):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer fake-google-token"
        u = urlparse(str(req.url))
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        seen.append(u.path)
        if u.path.endswith("/users"):
            assert q["customer"] == "my_customer"
            items, key = state["users"], "users"
        elif u.path.endswith("/groups"):
            items, key = state["groups"], "groups"
        elif u.path.endswith("/members"):
            gid = u.path.split("/")[-2]
            items, key = state["members"].get(gid, []), "members"
        else:
            return httpx.Response(404)
        start = int(q.get("pageToken", "0"))
        body = {key: items[start:start + PAGE]}
        if start + PAGE < len(items):
            body["nextPageToken"] = str(start + PAGE)
        return httpx.Response(200, json=body)
    return handler


def entra_fake(state: dict, seen: list):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer fake-graph-token"
        u = urlparse(str(req.url))
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        seen.append(u.path)
        assert "$select" in q
        if u.path.endswith("/users"):
            items = state["users"]
        elif u.path.endswith("/members"):
            items = state["members"].get(u.path.split("/")[-2], [])
        elif u.path.endswith("/groups"):
            items = state["groups"]
        else:
            return httpx.Response(404)
        start = int(q.get("$skiptoken", "0"))
        body = {"value": items[start:start + PAGE]}
        if start + PAGE < len(items):
            body["@odata.nextLink"] = f"{str(req.url).split('?')[0]}?$select={q['$select']}&$skiptoken={start + PAGE}"
        return httpx.Response(200, json=body)
    return handler


async def _tok_google():
    return "fake-google-token"


async def _tok_graph():
    return "fake-graph-token"


async def _keys(tid, info) -> set[str]:
    async with db.tenant_conn(tid) as conn:
        return set((await acl.principals_for(conn, uuid.UUID(tid), uuid.UUID(info["user_id"]))).principals)


async def test_google_directory_pull(tenant_factory):
    admin = await tenant_factory("admin@x.test", [])
    tid = admin["tenant_id"]
    users = {n: await tenant_factory(f"{n}@{d}", [], tenant=admin["tenant"])
             for n, d in (("alice", "x.test"), ("bob", "x.test"), ("carol", "x.test"), ("gus", "outside.test"))}
    state = {
        "users": [
            {"id": "u-alice", "primaryEmail": "alice@x.test", "aliases": ["alice.alt@x.test"],
             "name": {"fullName": "Alice"}},
            {"id": "u-bob", "primaryEmail": "bob@x.test"},
            {"id": "u-carol", "primaryEmail": "carol@x.test", "suspended": True},
            {"id": "u-admin", "primaryEmail": "admin@x.test"}],
        "groups": [
            {"id": "g-eng", "email": "eng@x.test", "name": "Engineering", "aliases": ["engineering@x.test"]},
            {"id": "g-team", "email": "team@x.test", "name": "Team"},
            {"id": "g-all", "email": "all@x.test", "name": "All"}],
        "members": {
            "g-eng": [{"id": "u-alice", "email": "alice@x.test", "type": "USER"},
                      {"id": "g-team", "email": "team@x.test", "type": "GROUP"}],
            "g-team": [{"id": "u-bob", "email": "bob@x.test", "type": "USER"},
                       {"id": "u-carol", "email": "carol@x.test", "type": "USER"},
                       {"id": "x-gus", "email": "gus@outside.test", "type": "EXTERNAL"}],
            "g-all": [{"id": "C123", "type": "CUSTOMER"}]},
    }
    seen: list[str] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(google_fake(state, seen))) as c:
        src = GoogleDirectory(c, _tok_google)
        stats = await sync_directory(tid, src)
        assert stats["users"] == 4 and stats["groups"] == 3 and stats["external"] == 1 and stats["deactivated"] == 1
        assert seen.count("/admin/directory/v1/users") == 2  # paged
        k = await _keys(tid, users["alice"])
        assert {"group:eng@x.test", "group:engineering@x.test", "user:alice.alt@x.test", "group:all@x.test"} <= k
        k = await _keys(tid, users["bob"])
        assert {"group:team@x.test", "group:eng@x.test", "group:all@x.test"} <= k  # nested team -> eng
        assert "group:eng@x.test" in await _keys(tid, users["gus"])  # external member of a nested group
        assert await _keys(tid, users["carol"]) == set()  # suspended: grants nothing
        # an edge another source asserts (sign-in claims / admin: group_membership) survives the reconcile
        async with db.tenant_conn(tid) as conn:
            await conn.execute("INSERT INTO group_membership VALUES (%s, 'eng@x.test', 'admin@x.test')", (tid,))
        # change: bob leaves team, team is deleted from the directory altogether next
        state["members"]["g-team"] = [m for m in state["members"]["g-team"] if m["id"] != "u-bob"]
        await sync_directory(tid, src)
        assert "group:eng@x.test" not in await _keys(tid, users["bob"])
        assert "group:all@x.test" in await _keys(tid, users["bob"])
        state["groups"] = [g for g in state["groups"] if g["id"] != "g-team"]
        state["members"].pop("g-team")
        st2 = await sync_directory(tid, src)
        assert st2["groups_removed"] == 1
        assert "group:eng@x.test" not in await _keys(tid, users["gus"])
        assert "group:eng@x.test" in await _keys(tid, admin)
        async with db.tenant_conn(tid) as conn:  # incremental closure still equals a rebuild
            before = await (await conn.execute("SELECT count(*) AS n FROM principal_closure")).fetchone()
            await conn.execute("SELECT closure_rebuild(%s)", (tid,))
            after = await (await conn.execute("SELECT count(*) AS n FROM principal_closure")).fetchone()
        assert before["n"] == after["n"]


async def test_entra_directory_pull_and_scim_coexistence(tenant_factory):
    admin = await tenant_factory("admin@y.test", [])
    tid = admin["tenant_id"]
    alice = await tenant_factory("alice@y.test", [], tenant=admin["tenant"])
    gus = await tenant_factory("gus@outside.test", [], tenant=admin["tenant"])
    dave = await tenant_factory("dave@y.test", [], tenant=admin["tenant"])
    g1, g2 = str(uuid.uuid4()), str(uuid.uuid4())
    state = {
        "users": [
            {"id": "oid-alice", "userPrincipalName": "alice.upn@y.test", "mail": "alice@y.test",
             "accountEnabled": True},
            {"id": "oid-gus", "userPrincipalName": "gus_outside.test#EXT#@y.onmicrosoft.com",
             "mail": "gus@outside.test", "userType": "Guest", "accountEnabled": True},
            {"id": "oid-dave", "userPrincipalName": "dave@y.test", "mail": "dave@y.test", "accountEnabled": False}],
        "groups": [{"id": g1, "displayName": "Finance", "mail": "finance@y.test", "securityEnabled": True},
                   {"id": g2, "displayName": "Finance guests", "mail": None, "securityEnabled": True}],
        "members": {
            g1: [{"@odata.type": "#microsoft.graph.user", "id": "oid-alice"},
                 {"@odata.type": "#microsoft.graph.group", "id": g2},
                 {"@odata.type": "#microsoft.graph.device", "id": "dev-1"},
                 {"@odata.type": "#microsoft.graph.user", "id": "oid-dave"}],
            g2: [{"@odata.type": "#microsoft.graph.user", "id": "oid-gus"}]},
    }
    seen: list[str] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(entra_fake(state, seen))) as c:
        src = EntraDirectory(c, _tok_graph)
        stats = await sync_directory(tid, src)
        assert stats["skipped_members"] == 1 and stats["deactivated"] == 1
        assert seen.count("/v1.0/users") == 2
        ka = await _keys(tid, alice)  # app_user alice@y.test matches the UPN principal through its mail alias
        assert {f"group:entra:{g1}", "group:finance@y.test", "user:alice.upn@y.test"} <= ka
        assert f"group:entra:{g1}" in await _keys(tid, gus)  # guest through nested group, matched by mail
        assert await _keys(tid, dave) == set()
        # SCIM from the same Entra tenant pushes a membership into the same group (key group:entra:<oid>):
        # the pull's reconcile must not remove it, and removing the pull's edge must not remove SCIM's.
        async with db.tenant_conn(tid) as conn:
            grp = await identity.find(conn, tid, f"group:entra:{g1}")
            adm = await identity.find(conn, tid, "user:admin@y.test")
            await identity.add_member(conn, tid, grp["id"], adm["id"], "scim")
            alice_p = await identity.find(conn, tid, "user:alice.upn@y.test")
            await identity.add_member(conn, tid, grp["id"], alice_p["id"], "scim")
        state["members"][g1] = [m for m in state["members"][g1] if m["id"] != "oid-alice"]
        await sync_directory(tid, src)
        assert f"group:entra:{g1}" in await _keys(tid, admin)
        assert f"group:entra:{g1}" in await _keys(tid, alice)  # still asserted by SCIM
        async with db.tenant_conn(tid) as conn:
            await identity.remove_member(conn, tid, grp["id"], alice_p["id"], "scim")
        assert f"group:entra:{g1}" not in await _keys(tid, alice)
