"""SharePoint/OneDrive connector against the fake Microsoft identity platform + Graph + SharePoint REST server:
auth (secret and certificate through MSAL), discovery, delta change detection, batched permissions, mapping,
site-group expansion, sharing links, inheritance changes, deletes, throttling, token expiry, diagnose, verify,
and zero leaks against the fake's own SharePoint semantics."""
import copy
import datetime as dt
import json
from pathlib import Path

import pytest

from agentsearch_connectors.sharepoint import diagnose, fake_graph, read, verify
from agentsearch_connectors.sharepoint import graph as graphmod
from agentsearch_connectors.sharepoint import perms as pm

FIX = Path(__file__).parent / "fixtures" / "sharepoint_company.json"
FIN = "b!fin0000000000000000000000000000000000000001"


def load() -> dict:
    return json.loads(FIX.read_text())


@pytest.fixture(scope="module")
def cert():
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
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    cert_pem = c.public_bytes(serialization.Encoding.PEM).decode()
    return {"bundle": key_pem + cert_pem, "public": cert_pem}


@pytest.fixture
def tenant(monkeypatch, cert):
    monkeypatch.setenv("AS_CONNECTOR_FIXTURES", "1")
    monkeypatch.setattr(graphmod, "_sleep", lambda s: None)
    servers = []

    def make(data=None, **over):
        d = copy.deepcopy(data or load())
        d["certificate_pem_public"] = cert["public"]
        d.update(over)
        srv, t = fake_graph.serve(d)
        servers.append(srv)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        config = {"tenant_id": d["tenant_id"], "client_id": d["client_id"], "certificate_pem": cert["bundle"],
                  "_graph_base": base + "/v1.0", "_login_base": base, "_sharepoint_base": base + "/sp",
                  "sites": "all", "include_onedrive": "true"}
        return t, config, d

    yield make
    for s in servers:
        s.shutdown()


def sync(config, known=None, cp=None, max_records=500):
    known, out, stats = dict(known or {}), {}, {}
    for _ in range(1000):
        recs = list(read({"config": config, "checkpoint": cp, "known": known, "max_records": max_records}))
        assert recs[-1]["type"] == "checkpoint" and sum(r["type"] == "checkpoint" for r in recs) == 1
        for r in recs[:-1]:
            out.setdefault(r["type"], []).append(r)
            if r["type"] == "record":
                known[r["doc"]["source_id"]] = r["doc"]["revision"]
            elif r["type"] in ("acl", "skip") and r.get("revision"):
                known[r["source_id"]] = r["revision"]
            elif r["type"] == "delete":
                known.pop(r["source_id"], None)
        for k, v in recs[-1]["stats"].items():
            stats[k] = stats.get(k, 0) + v
        cp = recs[-1]["checkpoint"]
        if recs[-1]["done"]:
            return out, cp, stats, known
    raise AssertionError("sync did not finish")


def item_id(t, name):
    return next(it["id"] for it in t.items.values() if it["name"] == name)


def product_view(out_all: list[dict], fixture: dict) -> dict[str, set[str]]:
    """agentsearch's evaluation per Entra user: the latest ACL of each document against the user's keys: own
    addresses, nested Entra groups (the directory pull), site-group members from principal records, the
    verified-domain grant for members (not guests), and user:entra:<oid> links."""
    docs: dict[str, set[str]] = {}
    for r in out_all:
        if r["type"] == "record":
            docs[r["doc"]["source_id"]] = set(r["doc"]["acl"])
        elif r["type"] == "acl":
            docs[r["source_id"]] = set(r["acl"])
        elif r["type"] == "delete":
            docs.pop(r["source_id"], None)
    sp_groups = {r["key"]: set(r["members"]) for r in out_all if r["type"] == "principal" and r["kind"] == "group"}
    t = fake_graph.Tenant(fixture)
    view = {}
    for oid, u in t.users.items():
        keys = {f"user:{u['mail'].lower()}", "public", f"user:entra:{oid}"}
        if u.get("upn") and "#ext#" not in u["upn"].lower():
            keys.add(f"user:{u['upn'].lower()}")
        keys |= {f"group:entra:{g}" for g in t.user_groups(oid)}
        if u.get("userType", "Member") == "Member":
            keys |= {f"domain:{d}" for d in fixture["org_domains"] if u["mail"].endswith("@" + d)}
        changed = True
        while changed:
            changed = False
            for g, mem in sp_groups.items():
                if g not in keys and keys & mem:
                    keys.add(g)
                    changed = True
        view[oid] = {s for s, acl in docs.items() if keys & acl}
    return view


def assert_no_leaks(t, view, docs, allowed_misses=()):
    for oid in t.users:
        want = set(t.truth(oid)) & docs
        have = view[oid]
        assert not have - want, f"{oid}: LEAK {sorted(have - want)}"
        assert not want - have - set(allowed_misses), f"{oid}: misses {sorted(want - have)}"


# ------------------------------------------------------------------------------------------------ mapping
def test_permission_mapping_rules():
    now = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    ctx = pm.Ctx(org_domains=["contoso.example"], site_collection="sc1",
                 site_groups={"6": pm.SiteGroup(id="6", everyone=True)})
    perms = [
        {"roles": ["read"], "grantedToV2": {"user": {"id": "U1", "email": "A@Contoso.Example"},
                                            "siteUser": {"loginName": "i:0#.f|membership|alice.upn@contoso.example"}}},
        {"roles": ["read"], "grantedToV2": {"group": {"id": "G1"}}},
        {"roles": ["read"], "grantedToV2": {"siteGroup": {"id": "6"}}},
        {"roles": ["read"], "grantedToV2": {"siteUser": {"loginName": "c:0o.c|federateddirectoryclaimprovider|g2_o"}}},
        {"roles": ["read"], "link": {"scope": "anonymous"}},
        {"roles": ["read"], "link": {"scope": "existingAccess"}},
        {"roles": ["read"], "link": {"scope": "users"}, "expirationDateTime": "2026-01-01T00:00:00Z",
         "grantedToIdentitiesV2": [{"user": {"email": "late@contoso.example"}}]},
        {"roles": [], "grantedToV2": {"user": {"email": "noroles@contoso.example"}}},
        {"roles": ["read"], "grantedToV2": {"application": {"id": "app"}}},
        {"roles": ["read"], "grantedToV2": {"user": {"id": "OID-ONLY"}}},
    ]
    m = pm.map_permissions(perms, ctx, now)
    assert m.allow == {"user:a@contoso.example", "user:alice.upn@contoso.example", "group:entra:g1",
                       "group:sp:sc1:6", "domain:contoso.example", "group:entra:g2:owners",
                       "user:entra:oid-only"}
    assert m.flags >= {"anonymous_link", "everyone"} and m.links == {"user:entra:oid-only": "oid-only"}
    m2 = pm.map_permissions([{"roles": ["read"], "link": {"scope": "anonymous"}}],
                            pm.Ctx(org_domains=["c.example"], anonymous_links="organization"), now)
    assert m2.allow == {"domain:c.example"}  # opt-in: never `public`
    m3 = pm.map_permissions([{"roles": ["read"], "link": {"scope": "organization"}}], pm.Ctx(), now)
    assert m3.allow == set() and "org_unmapped" in m3.flags


def test_site_group_members_from_rest():
    sg = pm.site_group_from_rest("5", "Members", [
        {"LoginName": "i:0#.f|membership|hford@contoso.example", "Email": "henry.ford@contoso.example"},
        {"LoginName": "c:0t.c|tenant|G9"},
        {"LoginName": "c:0-.f|rolemanager|spo-grid-all-users/t1"},
        {"LoginName": "i:0#.f|membership|x_outlook.com#ext#@contoso.onmicrosoft.com", "Email": "x@outlook.com"},
        {"LoginName": "SHAREPOINT\\system"}], pm.Ctx())
    assert sg.members == ["user:henry.ford@contoso.example", "group:entra:g9", "user:x@outlook.com"]
    assert sg.everyone and sg.aliases == {"user:henry.ford@contoso.example": ["user:hford@contoso.example"]}


# ------------------------------------------------------------------------------------------------ sync
def test_full_sync_zero_leaks_with_certificate(tenant):
    t, config, data = tenant()
    out, cp, stats, known = sync(config)
    docs = {r["doc"]["source_id"] for r in out["record"]}
    assert len(docs) == 14 and stats["permission_reads"] == 14 and stats["batch_calls"] >= 1
    assert {r["key"] for r in out["principal"] if r["kind"] == "group"} == {
        f"group:sp:5c1a0000-0000-0000-0000-000000000001:{g}" for g in ("3", "4", "5", "6")}
    assert t.counts.get("token_sharepoint_cert") and t.counts.get("token_graph_cert")
    flat = [r for k in ("record", "principal") for r in out.get(k, [])]
    assert_no_leaks(t, product_view(flat, data), docs)
    minutes = next(r["doc"] for r in out["record"] if r["doc"]["title"] == "minutes")
    assert "anonymous_link" in minutes["flags"] and stats["anonymous_links"] == 1
    assert next(r["doc"] for r in out["record"] if r["doc"]["title"] == "all-hands")["acl"] == ["domain:contoso.example"]


def test_secret_cannot_expand_site_groups_and_narrows(tenant):
    t, config, data = tenant()
    config = {**config, "client_secret": data["client_secret"]}
    config.pop("certificate_pem")
    out, _, stats, _ = sync(config)
    assert not [r for r in out.get("principal", []) if r["kind"] == "group"]
    assert stats["sp_rest_calls"] == 0
    flat = out["record"] + out.get("principal", [])
    view = product_view(flat, data)
    for oid in t.users:  # narrower than SharePoint, never wider
        assert not view[oid] - set(t.truth(oid)), oid


def test_no_change_resync_reads_only_delta(tenant):
    t, config, _ = tenant()
    out, cp, s1, known = sync(config)
    out2, cp, s2, known = sync(config, known, cp)
    assert s2.get("permission_reads", 0) == 0 and s2.get("downloaded", 0) == 0 and "record" not in out2
    assert s2["delta_pages"] == 2  # one per drive
    assert {r["kind"] for r in out2["principal"]} >= {"group"}  # site groups refreshed each round


def test_changes_inheritance_links_and_deletes(tenant):
    t, config, data = tenant()
    out, cp, _, known = sync(config)
    all_recs = [r for k in ("record", "principal") for r in out.get(k, [])]
    reports, q4, board = item_id(t, "reports"), item_id(t, "q4.txt"), item_id(t, "board")
    hr = "g0000000-0000-0000-0000-000000000a11"
    t.mutate([
        # folder permission change: q4 and q4-draft inherit it but do not appear in delta
        {"op": "set_perms", "drive": FIN, "item": reports, "inherit": False,
         "perms": [{"roles": ["read"], "grantedToV2": {"group": {"id": hr}}}]},
        {"op": "edit", "drive": FIN, "item": item_id(t, "budget.txt"), "text": "Budget v2, revised for 2027."},
        {"op": "set_perms", "drive": FIN, "item": item_id(t, "all-hands.txt"), "inherit": False, "perms": []},
        {"op": "delete", "drive": FIN, "item": board},  # minutes.txt vanishes silently with it
        {"op": "rename", "drive": FIN, "item": item_id(t, "henry.txt"), "name": "henry-renamed.txt"},
    ])
    out2, cp, s2, known = sync(config, known, cp)
    acl = {r["source_id"].split(":")[1]: r["acl"] for r in out2.get("acl", [])}
    assert acl[q4] == [f"group:entra:{hr}"]
    assert acl[item_id(t, "all-hands.txt")] == []
    assert {r["doc"]["title"] for r in out2["record"]} == {"budget", "henry-renamed"}
    assert f"{FIN}:{item_id(t, 'minutes.txt')}" in {r["source_id"] for r in out2["delete"]}
    assert s2["downloaded"] == 2
    all_recs += [r for k in ("record", "acl", "delete", "principal") for r in out2.get(k, [])]
    live = {s for s, rev in known.items() if not rev.endswith(".-")}  # indexed documents (not skipped files)
    view = product_view(all_recs, data)
    for oid in t.users:
        want = set(t.truth(oid)) & live
        assert view[oid] & live == want, oid


def test_throttling_is_retried(tenant):
    t, config, _ = tenant(throttle_every=3)
    out, _, stats, _ = sync(config, max_records=4)
    assert len(out["record"]) == 14 and stats["throttled"] > 3


def test_delta_token_expiry_resyncs(tenant, monkeypatch):
    t, config, _ = tenant()
    out, cp, _, known = sync(config)
    cp["cursors"][FIN]["delta"] = cp["cursors"][FIN]["delta"].replace("token=", "token=gone")
    orig = fake_graph.Handler._delta

    def gone(self, did, q, base, headers):
        if q.get("token", "").startswith("gone"):
            return 410, {"error": {"code": "resyncRequired", "message": "Resync required."}}, {}
        return orig(self, did, q, base, headers)
    monkeypatch.setattr(fake_graph.Handler, "_delta", gone)
    out2, cp, s2, known = sync(config, known, cp)
    assert s2["downloaded"] == 0 and s2["permission_reads"] == 12 and "delete" not in out2


def test_full_reconcile_round(tenant):
    t, config, _ = tenant()
    out, cp, _, known = sync(config)
    cp["last_full"] = "2020-01-01T00:00:00+00:00"
    out2, cp2, s2, _ = sync(config, known, cp)
    assert s2["permission_reads"] == 14 and s2["downloaded"] == 0 and cp2["last_full"] > "2026"


def test_org_domains_from_tenant_or_config(tenant):
    t, config, _ = tenant(organization_forbidden=True)
    out, _, _, _ = sync(config)
    allhands = next(r["doc"] for r in out["record"] if r["doc"]["title"] == "all-hands")
    assert allhands["acl"] == [] and "org_unmapped" in allhands["flags"]
    out, _, _, _ = sync({**config, "org_domains": "contoso.example"})
    assert next(r["doc"] for r in out["record"] if r["doc"]["title"] == "all-hands")["acl"] == [
        "domain:contoso.example"]


def test_site_scope_list(tenant):
    t, config, _ = tenant()
    out, cp, _, _ = sync({**config, "sites": "https://contoso.sharepoint.com/sites/finance",
                          "include_onedrive": "false"})
    assert len(out["record"]) == 12 and list(cp["drives"]) == [FIN]


def test_diagnose_paths(tenant):
    t, config, data = tenant()
    assert [d["status"] for d in diagnose({"config": config})] == ["ok"] * 6
    sec = {**config, "client_secret": data["client_secret"]}
    sec.pop("certificate_pem")
    d = list(diagnose({"config": sec}))
    assert [x["status"] for x in d] == ["ok", "ok", "ok", "ok", "skipped", "ok"]
    bad = list(diagnose({"config": {**sec, "client_secret": "nope"}}))
    assert bad[1]["status"] == "fail" and "secret" in bad[1]["message"] and bad[2]["status"] == "skipped"
    bad = list(diagnose({"config": {**sec, "client_id": "other"}}))
    assert "No application" in bad[1]["message"]
    bad = list(diagnose({"config": {**config, "sites": "https://contoso.sharepoint.com/sites/nope"}}))
    assert bad[2]["status"] == "fail" and "not found" in bad[2]["message"].lower()
    bad = list(diagnose({"config": {**config, "certificate_pem": "garbage"}}))
    assert bad[0]["status"] == "fail" and "certificate" in bad[0]["message"].lower()


def test_verify(tenant):
    t, config, _ = tenant()
    q4 = f"{FIN}:{item_id(t, 'q4.txt')}"
    v = lambda sid, email: next(verify({"config": config, "source_id": sid, "user_email": email}))["outcome"]
    assert v(q4, "carol@contoso.example") == "ok"  # Auditors -> FinReports (checkMemberGroups, transitive)
    assert v(q4, "dave@contoso.example") == "denied"
    assert v(f"{FIN}:{item_id(t, 'all-hands.txt')}", "erin@contoso.example") == "ok"
    assert v(f"{FIN}:{item_id(t, 'all-hands.txt')}", "gwen@partner.example") == "denied"  # guest
    assert v(f"{FIN}:{item_id(t, 'budget.txt')}", "dave@contoso.example") == "unsupported"  # site groups only
    assert v(f"{FIN}:NOPE", "dave@contoso.example") == "missing"


def test_endpoint_overrides_need_the_env(monkeypatch):
    monkeypatch.delenv("AS_CONNECTOR_FIXTURES", raising=False)
    assert graphmod.endpoints({"_graph_base": "http://evil", "_login_base": "http://evil"}) == \
        ("https://graph.microsoft.com/v1.0", "https://login.microsoftonline.com")
    assert graphmod.endpoints({"cloud": "usgov"})[0] == "https://graph.microsoft.us/v1.0"
