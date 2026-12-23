"""SCIM 2.0 conformance (ee pack): replay of Entra ID and Okta provisioning request sequences
(tests/ee/scim_sequences/*.json, built from the IdPs' documented example requests), plus the identity-graph and
visibility effects of provisioning, auth, tenant isolation, and unit tests of the filter and PATCH engines.

There are no live Entra/Okta tenants: these are simulated replays. The live end-to-end gate (provisioning from a
real Entra ID and Okta tenant) is still pending.
"""
import json
import uuid
from pathlib import Path

import httpx
import pytest

from agentsearch import acl, db, identity
from agentsearch.api.app import create_app
from agentsearch.ee.scim import filter as F
from agentsearch.ee.scim import patch as P
from agentsearch.ee.scim.router import create_token

pytestmark = pytest.mark.integration
SEQ = Path(__file__).parent / "scim_sequences"


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        yield c


def _get(obj, path: str):
    """Dotted path into a response; `a.#` is a length; URN keys (which contain dots) are kept whole."""
    parts: list[str] = []
    rest = path
    if rest.startswith("urn:"):
        cut = rest.find(".", rest.rfind(":"))
        parts.append(rest if cut < 0 else rest[:cut])
        rest = "" if cut < 0 else rest[cut + 1:]
    parts += [p for p in rest.split(".") if p]
    cur = obj
    for p in parts:
        if p == "#":
            return len(cur)
        if isinstance(cur, list):
            cur = cur[int(p)]
        elif isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            raise KeyError(path)
    return cur


def _subst(v, saved: dict):
    if isinstance(v, str):
        for k, x in saved.items():
            v = v.replace("{" + k + "}", x)
        return v
    if isinstance(v, list):
        return [_subst(x, saved) for x in v]
    if isinstance(v, dict):
        return {k: _subst(x, saved) for k, x in v.items()}
    return v


async def _replay(http, token: str, name: str) -> int:
    seq = json.loads((SEQ / f"{name}.json").read_text())
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/scim+json"}
    saved: dict[str, str] = {}
    for st in seq["steps"]:
        path = "/scim/v2" + _subst(st["path"], saved)
        body = _subst(st.get("body"), saved)
        r = await http.request(st["method"], path, headers=h,
                               content=json.dumps(body) if body is not None else None)
        where = f"{name}: {st['name']} ({st['method']} {path})"
        assert r.status_code == st["status"], f"{where}: {r.status_code} {r.text[:300]}"
        if r.status_code != 204:
            assert r.headers["content-type"].startswith("application/scim+json"), where
        out = r.json() if r.content else None
        for k, v in (st.get("save") or {}).items():
            saved[k] = out[v]
        for k, want in (st.get("expect") or {}).items():
            if k.startswith("!"):
                with pytest.raises((KeyError, IndexError)):
                    _get(out, k[1:])
                continue
            assert _get(out, k) == _subst(want, saved), f"{where}: {k} = {_get(out, k)!r}, want {want!r}"
        for k in ("totalResults", "startIndex", "itemsPerPage"):
            if out and k in out:
                assert isinstance(out[k], int), f"{where}: {k} must be an integer"
    return len(seq["steps"])


@pytest.mark.parametrize("idp", ["entra", "okta"])
async def test_provisioning_sequence(idp, tenant_factory, http):
    info = await tenant_factory(f"admin@{idp}.test", [])
    tok = await create_token(info["tenant_id"], idp, f"{idp} conformance")
    n = await _replay(http, tok["token"], idp)
    assert n >= 20


async def test_auth_and_tenant_isolation(tenant_factory, http):
    a = await tenant_factory("admin@a.test", [])
    b = await tenant_factory("admin@b.test", [])
    ta = (await create_token(a["tenant_id"], "entra", None))["token"]
    tb = (await create_token(b["tenant_id"], "okta", None))["token"]
    for h in ({}, {"Authorization": "Bearer nope"}, {"Authorization": f"Bearer {a['api_key']}"}):
        r = await http.get("/scim/v2/Users", headers=h)
        assert r.status_code == 401 and r.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
    r = await http.post("/scim/v2/Users", headers={"Authorization": f"Bearer {ta}"},
                        json={"userName": "x@a.test", "active": True})
    uid = r.json()["id"]
    assert (await http.get(f"/scim/v2/Users/{uid}", headers={"Authorization": f"Bearer {tb}"})).status_code == 404
    listed = (await http.get("/scim/v2/Users", headers={"Authorization": f"Bearer {tb}"})).json()
    assert listed["totalResults"] == 0
    # token admin API: only the hash is stored; revocation takes effect at once
    ah = {"Authorization": f"Bearer {a['api_key']}"}
    toks = (await http.get("/v1/tenant/scim-tokens", headers=ah)).json()["tokens"]
    assert len(toks) == 1 and "token" not in toks[0] and toks[0]["prefix"] == ta[:10]
    async with db.system_conn() as conn:
        row = await (await conn.execute("SELECT token_hash FROM scim_token WHERE id = %s", (toks[0]["id"],))).fetchone()
    assert ta not in row["token_hash"]
    assert (await http.delete(f"/v1/tenant/scim-tokens/{toks[0]['id']}", headers=ah)).status_code == 204
    assert (await http.get("/scim/v2/Users", headers={"Authorization": f"Bearer {ta}"})).status_code == 401
    made = (await http.post("/v1/tenant/scim-tokens", headers=ah, json={"source": "okta"})).json()
    assert made["token"].startswith("scim_") and made["source"] == "okta"


async def test_bad_filter_and_patch_are_scim_errors(tenant_factory, http):
    a = await tenant_factory("admin@c.test", [])
    h = {"Authorization": f"Bearer {(await create_token(a['tenant_id'], 'generic', None))['token']}"}
    r = await http.get('/scim/v2/Users?filter=userName zz "x"', headers=h)
    assert r.status_code == 400 and r.json()["scimType"] == "invalidFilter"
    uid = (await http.post("/scim/v2/Users", headers=h, json={"userName": "p@c.test"})).json()["id"]
    r = await http.patch(f"/scim/v2/Users/{uid}", headers=h, json={"Operations": [{"op": "move", "path": "x"}]})
    assert r.status_code == 400 and r.json()["scimType"] == "invalidSyntax"
    r = await http.post("/scim/v2/Users", headers=h, json={"displayName": "no user name"})
    assert r.status_code == 400 and r.json()["scimType"] == "invalidValue"


async def _visible(tid: str, uid: str, doc_ids: list[str]) -> set[str]:
    async with db.tenant_conn(tid) as conn:
        p = await acl.principals_for(conn, uuid.UUID(tid), uuid.UUID(uid))
        return set(await acl.readable_docs(conn, p, doc_ids))


async def _doc(tid: str, key: str, allow: list[str], deny: list[str] = ()) -> str:
    async with db.tenant_conn(tid) as conn:
        c = await (await conn.execute("SELECT id FROM connector LIMIT 1")).fetchone()
        if c is None:
            c = await (await conn.execute("INSERT INTO connector (tenant_id, kind, name) VALUES (%s, 'files', 's') "
                                          "RETURNING id", (tid,))).fetchone()
        did = f"{c['id']}:{key}"
        await conn.execute("INSERT INTO document (tenant_id, id, connector_id, source_id, content_hash) "
                           "VALUES (%s, %s, %s, %s, 'h')", (tid, did, c["id"], key))
        for p in allow:
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal) VALUES (%s, %s, %s)",
                               (tid, did, p))
        for p in deny:
            await conn.execute("INSERT INTO document_acl (tenant_id, doc_id, principal, effect) "
                               "VALUES (%s, %s, %s, 'deny')", (tid, did, p))
    return did


async def test_provisioning_drives_visibility_nesting_deny_and_deprovisioning(tenant_factory, http):
    """Entra pushes users and nested groups; documents shared with the Entra group (group:entra:<object id>, the
    key SharePoint ACLs and the Graph pull use) become visible through the nesting, a deny on a nested group
    wins, membership removal and deactivation take effect on the next request, and deactivation revokes the
    account's sessions and keys at once."""
    admin = await tenant_factory("admin@d.test", [])
    tid = admin["tenant_id"]
    alice = await tenant_factory("alice@d.test", [], tenant=admin["tenant"])  # signed in before SCIM: adopted
    h = {"Authorization": f"Bearer {(await create_token(tid, 'entra', None))['token']}"}
    u = (await http.post("/scim/v2/Users", headers=h, json={
        "userName": "alice.upn@d.test", "externalId": "oid-alice", "active": True,
        "emails": [{"primary": True, "type": "work", "value": "alice@d.test"}]})).json()
    assert u["userName"] == "alice.upn@d.test"
    eng = (await http.post("/scim/v2/Groups", headers=h, json={"displayName": "Engineering",
                                                                "externalId": "oid-eng"})).json()
    contractors = (await http.post("/scim/v2/Groups", headers=h, json={
        "displayName": "Contractors", "externalId": "oid-contr", "members": [{"value": u["id"]}]})).json()
    # nested: Contractors is a member of Engineering
    r = await http.patch(f"/scim/v2/Groups/{eng['id']}", headers=h, json={
        "Operations": [{"op": "Add", "path": "members", "value": [{"value": contractors["id"]}]}]})
    assert r.status_code == 204
    d_eng = await _doc(tid, "eng", ["group:entra:oid-eng"])
    d_deny = await _doc(tid, "eng-internal", ["group:entra:oid-eng"], ["group:entra:oid-contr"])
    d_upn = await _doc(tid, "upn", ["user:alice.upn@d.test"])
    docs = [d_eng, d_deny, d_upn]
    assert await _visible(tid, alice["user_id"], docs) == {d_eng, d_upn}
    # removing alice from Contractors removes both the nested grant and the deny
    r = await http.patch(f"/scim/v2/Groups/{contractors['id']}", headers=h, json={
        "Operations": [{"op": "remove", "path": f'members[value eq "{u["id"]}"]'}]})
    assert r.status_code == 204
    assert await _visible(tid, alice["user_id"], docs) == {d_upn}
    await http.patch(f"/scim/v2/Groups/{eng['id']}", headers=h, json={
        "Operations": [{"op": "Add", "path": "members", "value": [{"value": u["id"]}]}]})
    assert await _visible(tid, alice["user_id"], docs) == {d_eng, d_deny, d_upn}
    # deprovisioning: nothing visible, the session/API key stops working at once
    me = await http.get("/v1/me", headers={"Authorization": f"Bearer {alice['api_key']}"})
    assert me.status_code == 200
    r = await http.patch(f"/scim/v2/Users/{u['id']}", headers=h, json={
        "Operations": [{"op": "Replace", "path": "active", "value": "False"}]})
    assert r.json()["active"] is False
    assert await _visible(tid, alice["user_id"], docs) == set()
    assert (await http.get("/v1/me", headers={"Authorization": f"Bearer {alice['api_key']}"})).status_code == 401
    async with db.tenant_conn(tid) as conn:
        assert await identity.is_deactivated(conn, tid, "alice@d.test")
    # and a deprovisioned person cannot sign in again through SSO
    from agentsearch import sso
    cfg = sso.OidcConfig(tenant_id=uuid.UUID(tid), issuer="https://idp.test", client_id="c", client_secret_enc=None,
                         groups_claim="groups", allowed_domains=[], enabled=True)
    with pytest.raises(sso.SsoError) as e:
        await sso.provision(uuid.UUID(tid), "https://idp.test", {"sub": "s1", "email": "alice@d.test"}, cfg)
    assert e.value.code == "account_disabled"


async def test_scim_user_adopts_existing_principal_and_deleted_user_never_regrants(tenant_factory, http):
    admin = await tenant_factory("admin@e.test", [])
    tid = admin["tenant_id"]
    bob = await tenant_factory("bob@e.test", ["staff"], tenant=admin["tenant"])
    h = {"Authorization": f"Bearer {(await create_token(tid, 'okta', None))['token']}"}
    u = (await http.post("/scim/v2/Users", headers=h, json={"userName": "bob@e.test"})).json()
    d = await _doc(tid, "staff", ["group:staff"])
    assert await _visible(tid, bob["user_id"], [d]) == {d}  # local (sign-in/admin) groups still count
    assert (await http.delete(f"/scim/v2/Users/{u['id']}", headers=h)).status_code == 204
    assert await _visible(tid, bob["user_id"], [d]) == set()
    # re-provisioning reactivates the same principal
    u2 = (await http.post("/scim/v2/Users", headers=h, json={"userName": "bob@e.test", "active": True})).json()
    assert u2["active"] is True and u2["id"] != u["id"]
    assert await _visible(tid, bob["user_id"], [d]) == {d}


# ----------------------------------------------------------------------------------------------- unit tests
def test_filter_grammar():
    res = {"userName": "Alice@X.test", "externalId": "AbC", "active": True,
           "emails": [{"type": "work", "value": "a@x.test"}, {"type": "home", "value": "a@home.test"}],
           "members": [{"value": "u1"}, {"value": "u2"}], "name": {"givenName": "Alice"},
           "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User": {"department": "Eng"}}
    yes = ['userName eq "alice@x.test"', 'externalId eq "AbC"', 'emails[type eq "work" and value co "@x."]',
           'emails.value ew "home.test"', 'members eq "u2"', 'name.givenName sw "Al"', "active eq true",
           'not (userName eq "bob")', '(userName eq "x" or externalId eq "AbC") and active pr',
           'urn:ietf:params:scim:schemas:extension:enterprise:2.0:User:department eq "eng"',
           'urn:ietf:params:scim:schemas:core:2.0:User:userName eq "ALICE@x.test"', "emails pr"]
    no = ['externalId eq "abc"', 'emails[type eq "other"]', 'members eq "u3"', 'userName ne "alice@x.test"',
          "title pr"]
    for f in yes:
        assert F.matches(F.parse(f), res), f
    for f in no:
        assert not F.matches(F.parse(f), res), f
    for bad in ['userName zz "x"', "userName eq", '(userName eq "x"', 'userName eq "x" and', ""]:
        with pytest.raises(F.FilterError):
            F.parse(bad)


def test_patch_engine():
    base = {"userName": "a", "emails": [{"type": "work", "value": "old@x"}], "name": {"givenName": "A"}}
    out = P.apply(base, [{"op": "Replace", "path": 'emails[type eq "work"].value', "value": "new@x"},
                         {"op": "add", "path": 'emails[type eq "home"].value', "value": "h@x"},
                         {"op": "replace", "value": {"name.familyName": "B", "active": "False"}},
                         {"op": "remove", "path": "name.givenName"}])
    assert out["emails"] == [{"type": "work", "value": "new@x"}, {"type": "home", "value": "h@x"}]
    assert out["name"] == {"familyName": "B"} and out["active"] is False
    assert base["emails"][0]["value"] == "old@x"  # input untouched
    out = P.apply(out, [{"op": "remove", "path": 'emails[type eq "home"]'}])
    assert [e["type"] for e in out["emails"]] == ["work"]
    for bad in ([], [{"op": "remove"}], [{"op": "add", "value": 3}]):
        with pytest.raises(P.PatchError):
            P.apply(base, bad)
