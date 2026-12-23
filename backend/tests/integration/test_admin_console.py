"""Admin console backend: access explain / audience / overshared report checked against the synthetic
company drive's real ACL topology (nested groups, deny, domain and public sharing), connector permission status,
coverage, access probes and their erasure, the pilot setup checklist, model routing + doctor (fake provider, no
network), the audit viewer's actor filter and audited JSON export, and the tombstone list."""
import json
import uuid

import httpx
import pytest

from agentsearch import audit, cli, db
from agentsearch.access import explain as E
from agentsearch.access import reach as R
from agentsearch.api.app import create_app
from agentsearch.evals.company import Truth
from agentsearch.lifecycle import registry

pytestmark = pytest.mark.integration


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://localhost:8180",
                                 headers={"origin": "http://localhost:3000"}) as c:
        yield c
    await audit.drain()


async def _company():
    truth = Truth()
    tenant = f"t-admin-{uuid.uuid4().hex[:8]}"
    users = {u: await cli.bootstrap(tenant, v["email"], v["groups"], v["role"]) for u, v in truth.users.items()}
    tid = next(iter(users.values()))["tenant_id"]
    for child, parents in truth.t["nested_groups"].items():
        for parent in parents:
            await cli.group_nest(tenant, parent, child)
    await cli.set_verified_domains(tenant, [truth.t["domain"]])
    async with db.tenant_conn(tid) as conn:
        cid = (await (await conn.execute(
            "INSERT INTO connector (tenant_id, kind, name) VALUES (%s, 'files', 'company') RETURNING id",
            (tid,))).fetchone())["id"]
        for path, d in truth.docs.items():
            did = f"{cid}:{path}"
            await conn.execute(
                "INSERT INTO document (tenant_id, id, connector_id, source_id, title, uri, version, content_hash) "
                "VALUES (%s, %s, %s, %s, %s, %s, 1, 'h')", (tid, did, cid, path, d["title"], f"https://drive.test/{path}"))
            for p in set(d["acl"]) - set(d["deny"]):
                await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, %s)",
                                   (tid, did, p))
            for p in d["deny"]:
                await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal, effect) "
                                   "VALUES (%s, %s, %s, 'deny')", (tid, did, p))
    return truth, tenant, tid, cid, users


async def test_explain_and_audience_match_the_company_acl_topology(tenant_factory):
    truth, tenant, tid, cid, users = await _company()
    try:
        async with db.tenant_conn(tid) as conn:
            checked = denied = 0
            for u, v in truth.users.items():
                for path in truth.docs:
                    r = await E.explain(conn, tid, v["email"], f"{cid}:{path}", detail=False)
                    assert r["visible"] == truth.readable(u, path), (u, path, r)
                    assert (r["decision"] == "allowed") == r["visible"], (u, path, r)
                    denied += r["decision"] == "denied"
                    checked += 1
            assert checked == len(truth.users) * len(truth.docs) and denied > 0
            # full explanations: the path ends at the matched entry, deny explanations name the deny entry
            for path, d in list(truth.docs.items()):
                if not d["deny"]:
                    continue
                for _u, v in truth.users.items():
                    r = await E.explain(conn, tid, v["email"], f"{cid}:{path}")
                    assert r["consistent"]
                    for pth in r["paths"]:
                        assert pth["via"][0]["kind"] == "user"
                        if not pth["special"]:
                            assert pth["via"][-1]["key"] == pth["key"] or len(pth["via"]) == 1
                    if r["decision"] == "denied":
                        assert any(x["effect"] == "deny" for x in r["paths"]) and "deny" in r["summary"]
                        assert any(e["matched"] for e in r["deny"])
            # nested group path: fiona (finance-ap ⊂ finance) reaches a finance-only document through both groups
            fin = next(p for p, d in truth.docs.items() if d["acl"] == ["group:finance"] and not d["deny"])
            r = await E.explain(conn, tid, truth.users["fiona"]["email"], f"{cid}:{fin}")
            assert r["visible"] and [h["key"] for h in r["paths"][0]["via"]][-2:] == ["group:finance-ap",
                                                                                      "group:finance"]
            # audience of every document = the users the ground truth says can read it
            for path in truth.docs:
                doc = await R.document(conn, f"{cid}:{path}")
                a = await R.audience(conn, tid, doc, 500, 0)
                want = {v["email"] for u, v in truth.users.items() if truth.readable(u, path)}
                assert {x["email"] for x in a["users"]} == want, path
                assert a["count"] == len(want) and a["population"] == len(truth.users)
            # overshared: public and domain-wide documents are flagged, nothing a single group sees is
            rep = await R.overshared(conn, tid, limit=500, offset=0)
            flagged = {i["doc_id"].split(":", 1)[1]: i for i in rep["items"]}
            for path, d in truth.docs.items():
                if "public" in d["acl"]:
                    assert "public" in {x["kind"] for x in flagged[path]["reasons"]}
                if f"domain:{truth.t['domain']}" in d["acl"]:
                    assert "domain" in {x["kind"] for x in flagged[path]["reasons"]}
                if d["acl"] == ["group:board"]:
                    assert path not in flagged
            scores = [i["score"] for i in rep["items"]]
            assert scores == sorted(scores, reverse=True)
            assert rep["summary"]["flagged"] == len(rep["items"]) == rep["total"]
    finally:
        async with db.system_conn() as conn:
            await conn.execute("DELETE FROM tenant WHERE name = %s", (tenant,))


async def _small(tenant_factory, http):
    """admin + one user per role, a connector with: a public contract, an HR file denying a contractor, a document
    without ACL, a document naming an unknown group."""
    admin = await tenant_factory("boss@small.test", ["hr"])
    t = admin["tenant"]
    keys = {"admin": admin["api_key"]}
    for role in ("member", "security_admin", "auditor"):
        keys[role] = (await cli.bootstrap(t, f"{role.replace('_', '-')}@small.test", ["staff"], role))["api_key"]
    await cli.bootstrap(t, "carl@small.test", ["hr", "contractors"], "member")
    tid = admin["tenant_id"]
    async with db.tenant_conn(tid) as conn:
        cid = (await (await conn.execute(
            "INSERT INTO connector (tenant_id, kind, name) VALUES (%s, 'files', 'share') RETURNING id",
            (tid,))).fetchone())["id"]
        docs = {"msa": ("Master services agreement - Acme (confidential)", ["public"], []),
                "hr": ("Salary bands 2027", ["group:hr"], ["group:contractors"]),
                "orphan": ("Untitled", [], []),
                "unknown": ("Board minutes", ["group:board-secret"], [])}
        for k, (title, allow, deny) in docs.items():
            await conn.execute(
                "INSERT INTO document (tenant_id, id, connector_id, source_id, title, uri, version, content_hash) "
                "VALUES (%s, %s, %s, %s, %s, %s, 1, 'h')", (tid, f"{cid}:{k}", cid, k, title, f"https://src.test/{k}"))
            for p in allow:
                await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, %s)",
                                   (tid, f"{cid}:{k}", p))
            for p in deny:
                await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal, effect) VALUES "
                                   "(%s, %s, %s, 'deny')", (tid, f"{cid}:{k}", p))
        await conn.execute("INSERT INTO doc_card (tenant_id, doc_id, doc_version, doc_type, status) "
                           "VALUES (%s, %s, 1, 'contract', 'ok'), (%s, %s, 1, 'other', 'failed')",
                           (tid, f"{cid}:msa", tid, f"{cid}:hr"))
        await conn.execute("INSERT INTO sync_run (tenant_id, connector_id, workflow_id, status, finished_at) "
                           "VALUES (%s, %s, 'wf-test', 'completed', now())", (tid, cid))
    return {"tid": tid, "tenant": t, "cid": str(cid), "keys": keys, "http": http}


async def test_access_endpoints(tenant_factory, http):
    s = await _small(tenant_factory, http)
    h, cid = bearer(s["keys"]["admin"]), s["cid"]
    r = await http.get("/v1/tenant/access/explain", params={"user": "carl@small.test", "doc_id": f"{cid}:hr"}, headers=h)
    assert r.status_code == 200, r.text
    x = r.json()
    assert x["visible"] is False and x["decision"] == "denied" and x["consistent"]
    assert [e["key"] for e in x["deny"] if e["matched"]] == ["group:contractors"]
    assert x["paths"][0]["effect"] == "deny" and x["paths"][0]["via"][-1]["key"] == "group:contractors"
    assert x["asker_can_see"] is True  # boss is in hr
    r = (await http.get("/v1/tenant/access/explain", params={"user": "member@small.test", "doc_id": f"{cid}:msa"},
                        headers=h)).json()
    assert r["visible"] and r["paths"][0]["special"] == "public"
    r = (await http.get("/v1/tenant/access/explain", params={"user": "boss@small.test", "doc_id": f"{cid}:orphan"},
                        headers=h)).json()
    assert r["decision"] == "no_acl" and not r["visible"]
    assert (await http.get("/v1/tenant/access/explain", params={"user": "boss@small.test", "doc_id": "nope"},
                           headers=h)).status_code == 404
    aud = (await http.get("/v1/tenant/access/audience", params={"doc_id": f"{cid}:msa", "limit": 2},
                          headers=h)).json()
    assert aud["count"] == aud["population"] == 5 and len(aud["users"]) == 2 and aud["next_offset"] == 2
    assert aud["grants"][0]["broad"] == "public"
    over = (await http.get("/v1/tenant/access/overshared", headers=h)).json()
    top = over["items"][0]
    assert top["doc_id"] == f"{cid}:msa" and top["sensitive"] and top["uri"] == "https://src.test/msa"
    assert {x["kind"] for x in top["reasons"]} >= {"public", "broad_reach"}
    assert {s_["kind"] for s_ in top["sensitivity"]} == {"doc_type", "title"}
    perms = (await http.get("/v1/tenant/access/connectors", headers=h)).json()
    c = perms["connectors"][0]
    assert c["documents"] == 4 and c["documents_without_acl"] == 1 and c["broad_documents"] == 1
    assert c["principals_unresolved"] == 1 and c["last_acl_sync_at"]
    assert [u["key"] for u in perms["unresolved"]] == ["group:board-secret"]
    assert perms["identity"]["users"] >= 5 and "directory" in perms
    found = (await http.get("/v1/tenant/access/documents", params={"q": "salary"}, headers=h)).json()["items"]
    assert [d["doc_id"] for d in found] == [f"{cid}:hr"]
    ps = (await http.get("/v1/tenant/access/principals", params={"q": "carl"}, headers=h)).json()["items"]
    assert ps[0]["key"] == "user:carl@small.test" and ps[0]["has_account"]
    # the security admin reviews too; the auditor and the member cannot
    assert (await http.get("/v1/tenant/access/overshared", headers=bearer(s["keys"]["security_admin"]))).status_code == 200
    for role in ("auditor", "member"):
        assert (await http.get("/v1/tenant/access/overshared", headers=bearer(s["keys"][role]))).status_code == 403
    await audit.drain()
    acts = (await http.get("/v1/tenant/audit", params={"limit": 200}, headers=h)).json()["items"]
    assert {"access_explained", "access_audience_viewed", "overshare_report_viewed"} <= {a["action"] for a in acts}
    ex = next(a for a in acts if a["action"] == "access_explained")
    assert ex["details"]["user"].endswith("@small.test")  # plain email: user erasure redacts it


async def test_probes_setup_and_erasure(tenant_factory, http):
    s = await _small(tenant_factory, http)
    h, cid = bearer(s["keys"]["admin"]), s["cid"]
    setup = (await http.get("/v1/tenant/setup", headers=h)).json()
    st = {x["id"]: x["status"] for x in setup["steps"]}
    assert list(st) == ["idp", "directory", "source", "permissions", "models", "probes", "oversharing", "retention",
                        "roles", "audit"]
    assert st["source"] == "done" and st["permissions"] == "warn" and st["probes"] == "todo"
    assert st["roles"] == "done" and st["retention"] == "todo" and st["idp"] == "todo"
    assert (await http.get("/v1/tenant/setup", headers=bearer(s["keys"]["security_admin"]))).status_code == 403
    p1 = await http.post("/v1/tenant/access/probes", headers=h,
                         json={"user": "carl@small.test", "doc_id": f"{cid}:hr", "expect": "deny", "note": "contractor"})
    assert p1.status_code == 201 and p1.json()["last_result"] == "pass" and p1.json()["doc_title"] == "Salary bands 2027"
    p2 = (await http.post("/v1/tenant/access/probes", headers=h,
                          json={"user": "member@small.test", "doc_id": f"{cid}:hr", "expect": "allow"})).json()
    assert p2["last_result"] == "fail" and p2["last_visible"] is False
    st = {x["id"]: x for x in (await http.get("/v1/tenant/setup", headers=h)).json()["steps"]}
    assert st["probes"]["status"] == "warn"
    await http.put("/v1/tenant/retention", headers=h, json={"kind": "runs", "days": 30})
    run = (await http.post("/v1/tenant/access/probes/run", headers=h)).json()
    assert run["passed"] == 1 and run["failed"] == 1
    assert (await http.delete(f"/v1/tenant/access/probes/{p2['id']}", headers=h)).status_code == 204
    assert (await http.delete(f"/v1/tenant/access/probes/{p2['id']}", headers=h)).status_code == 404
    st = {x["id"]: x["status"] for x in (await http.get("/v1/tenant/setup", headers=h)).json()["steps"]}
    assert st["retention"] == "done" and st["probes"] == "todo"  # still needs an allow probe
    # erasure of the document removes its probes; the tombstone shows up in the list
    r = await http.post("/v1/tenant/erasure-requests/documents", headers=h, json={"doc_id": f"{cid}:hr"})
    assert r.status_code == 202
    store = registry.load()["access.probe_document"]
    subj = registry.Subject("document", s["tid"], r.json()["id"], "x", doc_id=f"{cid}:hr")
    assert await store.verify_document(subj) == 1
    assert await store.purge_document(subj) == 1 and await store.verify_document(subj) == 0
    tomb = (await http.get("/v1/tenant/erasure-tombstones", headers=bearer(s["keys"]["auditor"]))).json()["items"]
    assert len(tomb) == 1 and tomb[0]["connector_name"] == "share" and tomb[0]["request_state"] == "scheduled"
    # user erasure path of the probe store
    await http.post("/v1/tenant/access/probes", headers=h,
                    json={"user": "carl@small.test", "doc_id": f"{cid}:msa", "expect": "allow"})
    ustore = registry.load()["access.probe_user"]
    usubj = registry.Subject("user", s["tid"], str(uuid.uuid4()), "x", user_id="u", email="Carl@small.test")
    assert await ustore.purge_user(usubj) == 1 and await ustore.verify_user(usubj) == 0


async def test_coverage_models_doctor_and_audit(tenant_factory, http, tmp_path, monkeypatch):
    s = await _small(tenant_factory, http)
    h = bearer(s["keys"]["admin"])
    cov = (await http.get("/v1/tenant/coverage", headers=bearer(s["keys"]["security_admin"]))).json()
    assert cov["documents"] == 4 and cov["connectors"][0]["by_type"]["contract"] == 1
    types = {t["doc_type"]: t for t in cov["types"]}
    assert types["(none)"]["missing"] == 2 and types["other"]["failed"] == 1 and types["contract"]["ok"] == 1
    assert [f["title"] for f in cov["failed"]] == ["Salary bands 2027"]
    assert cov["index"]["stale"] == 4 and "backend" in cov["index"]
    # models: the routing table, then a doctor run with the fake provider written to a temp doctor file
    from agentsearch.config import settings
    from agentsearch.llm import routing
    monkeypatch.setattr(settings(), "model_doctor_file", tmp_path / "doctor.json")
    routing.reset()
    try:
        mv = (await http.get("/v1/tenant/models", headers=bearer(s["keys"]["security_admin"]))).json()
        assert len(mv["routes"]) == len(mv["stages"]) * len(mv["tiers"]) and mv["local_models_only"] is False
        model = mv["routes"][0]["model"]
        assert any(m_["name"] == model and m_["doctor"] is None for m_ in mv["models"])
        assert (await http.post("/v1/tenant/models/doctor", headers=bearer(s["keys"]["security_admin"]),
                                json={"model": model})).status_code == 403
        assert (await http.post("/v1/tenant/models/doctor", headers=h, json={"model": "nope-1"})).status_code == 400
        r = await http.post("/v1/tenant/models/doctor", headers=h, json={"model": model})
        assert r.status_code == 200, r.text
        assert r.json()["result"]["tier"] and r.json()["saved"] is False  # fake provider: never saved
        assert not (tmp_path / "doctor.json").exists()
        # a saved measurement (as `agentsearch model doctor --save` writes it) shows in the models view
        from agentsearch.llm import doctor as D
        D.save({**r.json()["result"], "params_b": None}, tmp_path / "doctor.json")
        assert json.loads((tmp_path / "doctor.json").read_text())["models"][model]["tier"]
        routing.reset()
        mv = (await http.get("/v1/tenant/models", headers=h)).json()
        assert next(m_ for m_ in mv["models"] if m_["name"] == model)["doctor"]["at"]
        monkeypatch.setattr(settings(), "admin_model_doctor", False)
        r = await http.post("/v1/tenant/models/doctor", headers=h, json={"model": model})
        assert r.status_code == 409 and r.json()["error"]["code"] == "doctor_disabled"
    finally:
        routing.reset()
    # audit viewer: actor filter, JSON export (itself audited)
    await audit.drain()
    page = (await http.get("/v1/tenant/audit", params={"actor": "BOSS@"}, headers=h)).json()["items"]
    assert page and all(a["actor_email"] == "boss@small.test" for a in page)
    assert any(a["action"] == "model_doctor_run" for a in page)
    assert (await http.get("/v1/tenant/audit", params={"actor": "nobody-here"}, headers=h)).json()["items"] == []
    r = await http.get("/v1/tenant/audit.json", params={"action": "model_doctor_run"},
                       headers=bearer(s["keys"]["auditor"]))
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    body = r.json()
    assert body["filters"]["action"] == "model_doctor_run" and len(body["items"]) == 1
    await audit.drain()
    ex = (await http.get("/v1/tenant/audit", params={"action": "audit_exported"}, headers=h)).json()["items"]
    assert ex[0]["details"]["format"] == "json" and ex[0]["actor_email"] == "auditor@small.test"
