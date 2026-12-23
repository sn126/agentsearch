"""Leak suite for the Microsoft-stack connectors: the SMB/NTFS and SharePoint/OneDrive connectors run
as real subprocesses through the product's sync task (connector_sync -> writer -> identity graph -> acl_set ->
chunk indexes) against their fixtures: the SMB fixture file system with a static AD directory, and the fake
Microsoft identity platform + Graph + SharePoint REST server, with the Entra directory pull providing users,
nested groups and aliases. For every workspace user, what the product lets them read (Postgres check, listing SQL,
each chunk index's real recall) is compared with the source's own semantics (Windows access check; SharePoint
effective permissions), before and after a round of changes:

- zero leaks; misses only where the mapping deliberately narrows (declared in the fixture);
- property: acl_set visibility equals a raw evaluation of the stored allow/deny rows against the user's
  principals (allow ∩ P ≠ ∅ ∧ deny ∩ P = ∅).

Fixtures: connectors/tests/fixtures/{smb_company,sharepoint_company}.json. Test-only connector config keys
(`_fixture`, `_graph_base`, ...) are honoured only with AS_CONNECTOR_FIXTURES=1 and refused by the API."""
import asyncio
import copy
import datetime as dt
import json
import os
import signal
import subprocess
import uuid

import httpx
import pytest
from projector_support import visible_in_index
from support import sync, workers

from agentsearch import acl, cli, db, identity, index
from agentsearch.agent.listing import LIST_CAP, ListingQuery, build_sql
from agentsearch.config import settings
from agentsearch.connectors import principals as cprin
from agentsearch.identity.directory import sync_directory
from agentsearch.identity.directory.entra import EntraDirectory
from agentsearch.index.mappings import ensure_indices
from agentsearch.projector import run_once

pytestmark = pytest.mark.integration
FIXTURES = settings().connectors_project / "tests" / "fixtures"


def connectors_py(*args: str) -> str:
    out = subprocess.run(["uv", "run", "--quiet", "--project", str(settings().connectors_project), "python", *args],
                         capture_output=True, text=True, timeout=120, check=True)
    return out.stdout


async def make_connector(tid, kind: str, config: dict) -> str:
    cid = str(uuid.uuid4())
    async with db.tenant_conn(tid) as conn:
        await conn.execute("INSERT INTO connector (id, tenant_id, kind, name, config) VALUES (%s, %s, %s, %s, "
                           "%s::jsonb)", (cid, tid, kind, kind, json.dumps(config)))
    return cid


async def check_views(tid, cid, users: dict[str, dict], truth: dict[str, set[str]], allowed_misses=frozenset()):
    """users: name -> bootstrap info; truth: name -> readable source ids. Every product view of every user is
    compared with the truth, and acl_set visibility with a raw evaluation of the document_acl rows."""
    while await run_once(tenant_id=tid) > 0:
        pass
    async with db.tenant_conn(tid) as conn:
        docs = {r["id"]: r["source_id"] for r in await (await conn.execute(
            "SELECT id, source_id FROM document WHERE connector_id = %s AND NOT deleted", (cid,))).fetchall()}
        rows = await (await conn.execute(
            "SELECT doc_id, principal, effect FROM document_acl WHERE doc_id = ANY(%s)", (list(docs),))).fetchall()
    raw: dict[str, tuple[set, set]] = {d: (set(), set()) for d in docs}
    for r in rows:
        raw[r["doc_id"]][1 if r["effect"] == "deny" else 0].add(r["principal"])
    indexed = set(docs.values())
    assert len({frozenset(v & indexed) for v in truth.values()}) > 3  # users really see different documents
    for name, info in users.items():
        want = truth[name] & indexed
        async with db.tenant_conn(tid) as conn:
            p = await acl.principals_for(conn, uuid.UUID(tid), uuid.UUID(info["user_id"]))
            got = {docs[k] for k in await acl.readable_docs(conn, p, list(docs))}
            sql, params = build_sql(p, ListingQuery(title_terms=[], cap=LIST_CAP))
            listed = {docs[r["id"]] for r in await (await conn.execute(sql, params)).fetchall() if r["id"] in docs}
        keys = set(p.principals)
        rawv = {docs[d] for d, (allow, deny) in raw.items() if allow & keys and not deny & keys}
        assert got == rawv, f"{name}: acl_set {sorted(got ^ rawv)} differs from the raw rows"
        views = [("postgres", got), ("listing", listed)]
        for backend in index.writer_names():
            views.append((f"{backend} recall", {docs[k] for k in await visible_in_index(p, backend) if k in docs}))
        for view, have in views:
            assert not have - want, f"{name}: LEAK via {view}: {sorted(have - want)}"
            assert not want - have - set(allowed_misses), f"{name}: {view} misses {sorted(want - have)}"
    return docs


# ------------------------------------------------------------------------------------------------ SMB
async def test_smb_fixture_zero_leaks_and_changes(tenant_factory, monkeypatch, tmp_path):
    monkeypatch.setenv("AS_CONNECTOR_FIXTURES", "1")
    if "opensearch" in index.configured():
        await ensure_indices()
    data = json.loads((FIXTURES / "smb_company.json").read_text())
    admin = await tenant_factory("admin@corp.example", [])
    tid = admin["tenant_id"]
    users = {n: await tenant_factory(u["email"], [], tenant=admin["tenant"]) for n, u in data["users"].items()}
    await cli.set_verified_domains(admin["tenant"], ["corp.example"])
    fx = tmp_path / "smb.json"
    fx.write_text(json.dumps(data))
    cid = await make_connector(tid, "smb", {"_fixture": str(fx), "shares": "docs", "everyone_domains": "corp.example"})

    def truth() -> dict[str, set[str]]:
        return {n: set(v) for n, v in json.loads(connectors_py("-m", "agentsearch_connectors.fixture_truth", "smb",
                                                               str(fx))).items()}
    try:
        async with workers():
            res = await sync(tid, cid)
            assert res["status"] == "completed", res
            assert res["upserted"] == 17 and res["stats"]["principals"] > 0
            t1 = truth()
            await check_views(tid, cid, users, t1, data["narrowing"])
            assert "docs/finance/budget.txt" in t1["gina"]  # three-deep AD nesting really exercised
            assert "docs/finance/reports/q4.txt" not in t1["gina"]  # deny on a group she is in
            async with db.tenant_conn(tid) as conn:
                assert await identity.find(conn, tid, "group:ad:S-1-5-21-100-200-300-1101")
                n = (await (await conn.execute("SELECT count(*) AS n FROM principal_alias WHERE source = %s",
                                               (cprin.source_for(cid),))).fetchone())["n"]
                assert n >= 1  # henry: UPN alias of his mail address

            # changes: a member leaves a nested group, an ACL-only edit, a content edit, a deleted folder
            dom = "S-1-5-21-100-200-300"
            data["directory"]["objects"][f"{dom}-1103"]["members"] = []  # gina leaves Auditors
            fin = data["fs"]["shares"]["docs"]["children"]["finance"]["children"]
            fin["budget.txt"]["acl"] = [["deny", f"{dom}-2002", "read"]]
            fin["budget.txt"]["ctime"] = "2026-02-01T00:00:00+00:00"
            data["fs"]["shares"]["docs"]["children"]["hr"]["children"]["reviews.txt"].update(
                text="Reviews v2 with more words in it.", mtime="2026-03-01T00:00:00+00:00")
            del data["fs"]["shares"]["docs"]["children"]["projects"]
            fx.write_text(json.dumps(data))
            res = await sync(tid, cid)
            assert res["status"] == "completed", res
            assert res["stats"]["acl_updated"] == 1 and res["upserted"] == 1 and res["deleted"] == 2, res
            await check_views(tid, cid, users, truth(), data["narrowing"])
            async with db.tenant_conn(tid) as conn:
                v = (await (await conn.execute("SELECT version FROM document WHERE id = %s",
                                               (f"{cid}:docs/finance/budget.txt",))).fetchone())["version"]
                assert v == 1  # ACL-only change: no new version, no re-embedding
    finally:
        for ix in index.writers():
            await ix.drop_tenant(tid)


# ------------------------------------------------------------------------------------------------ SharePoint
def _cert() -> dict:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "agentsearch test")])
    now = dt.datetime.now(dt.UTC)
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
         .not_valid_after(now + dt.timedelta(days=30)).sign(key, hashes.SHA256()))
    pub = c.public_bytes(serialization.Encoding.PEM).decode()
    return {"bundle": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()).decode() + pub, "public": pub}


def entra_handler(fixture: dict):
    """Graph /users, /groups, /groups/{id}/members for the directory pull, from the same fixture."""
    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/users"):
            items = [{"id": u["id"], "userPrincipalName": u["upn"], "mail": u["mail"], "accountEnabled": True,
                      "userType": u.get("userType", "Member")} for u in fixture["users"]]
        elif path.endswith("/groups"):
            items = [{"id": g["id"], "displayName": g["displayName"], "mail": g.get("mail"), "securityEnabled": True}
                     for g in fixture["groups"]]
        elif path.endswith("/members"):
            gid = path.split("/")[-2]
            g = next(g for g in fixture["groups"] if g["id"] == gid)
            items = [{"@odata.type": "#microsoft.graph.group" if m.startswith("g") else "#microsoft.graph.user",
                      "id": m} for m in g["members"]]
        else:
            return httpx.Response(404)
        return httpx.Response(200, json={"value": items})
    return handler


async def _tok():
    return "fake-graph-token"


async def test_sharepoint_fixture_zero_leaks_and_changes(tenant_factory, monkeypatch, tmp_path):
    monkeypatch.setenv("AS_CONNECTOR_FIXTURES", "1")
    if "opensearch" in index.configured():
        await ensure_indices()
    data = json.loads((FIXTURES / "sharepoint_company.json").read_text())
    cert = _cert()
    served = copy.deepcopy(data)
    served["certificate_pem_public"] = cert["public"]
    fx = tmp_path / "tenant.json"
    fx.write_text(json.dumps(served))
    proc = subprocess.Popen(["uv", "run", "--quiet", "--project", str(settings().connectors_project), "python", "-m",
                             "agentsearch_connectors.sharepoint.fake_graph", "--fixture", str(fx)],
                            stdout=subprocess.PIPE, text=True, start_new_session=True)
    admin = await tenant_factory("admin@contoso.example", [])
    tid = admin["tenant_id"]
    try:
        line = await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), 60)
        base = f"http://127.0.0.1:{int(line.split()[1])}"
        by_oid = {u["id"]: await tenant_factory(u["mail"], [], tenant=admin["tenant"]) for u in data["users"]}
        await cli.set_verified_domains(admin["tenant"], data["org_domains"])
        async with httpx.AsyncClient(transport=httpx.MockTransport(entra_handler(data))) as c:
            await sync_directory(tid, EntraDirectory(c, _tok))
        cid = await make_connector(tid, "sharepoint", {
            "tenant_id": data["tenant_id"], "client_id": data["client_id"], "certificate_pem": cert["bundle"],
            "sites": "all", "include_onedrive": "true",
            "_graph_base": base + "/v1.0", "_login_base": base, "_sharepoint_base": base + "/sp"})

        async def truth() -> dict[str, set[str]]:
            async with httpx.AsyncClient() as h:
                return {oid: set((await h.get(f"{base}/_admin/truth", params={"user": oid})).json()["readable"])
                        for oid in by_oid}

        async with workers():
            res = await sync(tid, cid)
            assert res["status"] == "completed", res
            assert res["upserted"] == 14 and res["stats"]["principals"] >= 4, res
            await check_views(tid, cid, by_oid, await truth())
            # changes: folder permissions replaced (inheriting files do not appear in delta), a file's org link
            # removed, a folder deleted (its child vanishes silently), a site-group member removed
            async with httpx.AsyncClient() as h:
                items = (await h.get(f"{base}/_admin/items")).json()
                ids = {v["name"]: v["id"] for v in items.values()}
                fin = next(v["drive"] for v in items.values() if v["name"] == "reports")
                r = await h.post(f"{base}/_admin/mutate", json={"ops": [
                    {"op": "set_perms", "drive": fin, "item": ids["reports"], "inherit": False,
                     "perms": [{"roles": ["read"], "grantedToV2": {"group": {"id": data["groups"][3]["id"]}}}]},
                    {"op": "set_perms", "drive": fin, "item": ids["all-hands.txt"], "inherit": False, "perms": []},
                    {"op": "delete", "drive": fin, "item": ids["board"]},
                    {"op": "site_group_members", "site": data["sites"][0]["id"], "group": "5", "members": []},
                ]})
                assert r.status_code == 200, r.text
            res = await sync(tid, cid)
            assert res["status"] == "completed", res
            assert res["stats"]["acl_updated"] >= 3 and res["deleted"] >= 1, res
            await check_views(tid, cid, by_oid, await truth())
    finally:
        os.killpg(proc.pid, signal.SIGKILL)  # the group: `uv run` does not pass the kill to its child
        for ix in index.writers():
            await ix.drop_tenant(tid)


# ------------------------------------------------------------------------------------------------ identity records
async def test_principal_records_namespace_and_forget(tenant_factory):
    admin = await tenant_factory("admin@q.example", [])
    tid = admin["tenant_id"]
    cid = await make_connector(tid, "smb", {"server": "x", "shares": "s"})
    async with db.tenant_conn(tid) as conn:
        ok = await cprin.apply(conn, tid, cid, "smb", {"type": "principal", "kind": "group", "key": "group:ad:S-1-5-21-1",
                                                      "members": ["user:admin@q.example", "user:new@q.example"]})
        assert ok == "group"
        # a connector may not write groups outside its namespace (e.g. take over an Entra group's members)
        assert await cprin.apply(conn, tid, cid, "smb", {"type": "principal", "kind": "group",
                                                         "key": "group:entra:abc", "members": []}) == "ignored"
        assert await cprin.apply(conn, tid, cid, "sharepoint", {"type": "principal", "kind": "group",
                                                                "key": "group:ad:S-1-5-21-1", "members": []}) == "ignored"
    async with db.tenant_conn(tid) as conn:
        p = await acl.principals_for(conn, uuid.UUID(tid), uuid.UUID(admin["user_id"]))
        assert "group:ad:S-1-5-21-1" in p.principals
        await cprin.forget(conn, tid, cid)
    async with db.tenant_conn(tid) as conn:
        p = await acl.principals_for(conn, uuid.UUID(tid), uuid.UUID(admin["user_id"]))
        assert "group:ad:S-1-5-21-1" not in p.principals


async def test_api_refuses_test_only_config_keys(tenant_factory):
    from agentsearch.api.app import create_app
    admin = await tenant_factory("admin@r.example", [])
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/connectors", headers={"authorization": f"Bearer {admin['api_key']}"}, json={
            "kind": "sharepoint", "name": "sp", "config": {"tenant_id": "t", "client_id": "c", "client_secret": "s",
                                                           "_graph_base": "http://127.0.0.1:1"}})
        assert r.status_code in (400, 422), r.text
