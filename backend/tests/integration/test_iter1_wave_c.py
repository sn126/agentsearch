"""OIDC SSO and audit actor snapshots. Real Postgres + Valkey, in-process app, and the
dev IdP (`mock-oidc` in deploy/compose.yaml, http://localhost:8085). Every sign-in here is a real authorization-code
round trip: the app's /start redirect is followed to the IdP, its login form is posted with the claims under test,
and the IdP's redirect (code + state) is handed to the app's /callback."""
import json
import os
import time
import uuid
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from agentsearch import audit, db, runlog, sso
from agentsearch.api.app import create_app
from agentsearch.auth import hash_key
from agentsearch.cli import bootstrap
from agentsearch.config import settings

pytestmark = pytest.mark.integration
IDP = os.environ.get("AS_TEST_OIDC_URL", "http://localhost:8085")  # scripts/ci runs its own mock-oidc
CLIENT_ID = "agentsearch-test"


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture(scope="module", autouse=True)
def _idp_up():
    # scripts/ci sets AS_TEST_OIDC_URL and starts its own mock IdP: there an unreachable IdP is a failure, not a skip
    # (a silent skip hid 18 SSO tests once). Retry briefly: the container can be slow under a loaded Docker host.
    last: Exception | None = None
    for _ in range(15):
        try:
            httpx.get(f"{IDP}/default/.well-known/openid-configuration", timeout=5).raise_for_status()
            return
        except Exception as e:
            last = e
            time.sleep(2)
    if os.environ.get("AS_TEST_OIDC_URL"):
        pytest.fail(f"mock IdP at {IDP} unreachable in CI: {last!r}")
    pytest.skip("mock IdP not running (docker compose -f deploy/compose.yaml up -d mock-oidc)")


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        yield c
    await audit.drain()


@pytest.fixture
async def world(http, tenant_factory):
    admin = await tenant_factory("boss@acme.test", ["eng"])
    issuer = f"{IDP}/t{uuid.uuid4().hex[:10]}"  # an issuer of its own (the mock signs per issuer id)
    w = {"http": http, "admin": bearer(admin["api_key"]), "tid": admin["tenant_id"], "admin_id": admin["user_id"],
         "workspace": admin["tenant"], "issuer": issuer}
    await configure(w)
    return w


async def configure(w, **over):
    body = {"issuer": w["issuer"], "client_id": CLIENT_ID, "groups_claim": "groups", "allowed_domains": [],
            "enabled": True, **over}
    r = await w["http"].put("/v1/tenant/sso", headers=w["admin"], json=body)
    assert r.status_code == 200, r.text
    return r.json()


def fragment(location: str) -> dict:
    u = urlsplit(location)
    assert f"{u.scheme}://{u.netloc}" == settings().web_url.rstrip("/") and u.path == "/auth/callback", location
    assert not u.query, "values must travel in the fragment, never the query string"
    return dict(parse_qsl(u.fragment))


async def start(http, workspace, return_to=None) -> str:
    params = {"workspace": workspace} | ({"return_to": return_to} if return_to else {})
    r = await http.get("/v1/auth/oidc/start", params=params)
    assert r.status_code == 302, r.text
    return r.headers["location"]


async def idp_login(auth_url: str, username: str, claims: dict) -> dict:
    """Play the browser at the IdP: open the authorize URL (login page), post the form, read the redirect."""
    async with httpx.AsyncClient(timeout=10) as b:
        page = await b.get(auth_url)
        assert page.status_code == 200 and 'name="username"' in page.text, page.text[:300]
        r = await b.post(auth_url, data={"username": username, "claims": json.dumps(claims)})
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith(sso.redirect_uri()), loc
    return dict(parse_qsl(urlsplit(loc).query))


async def callback(http, params: dict) -> dict:
    """The session now arrives as the HttpOnly cookie, never in the fragment; tests still use the
    token as a bearer, so it is returned under "token"."""
    from support import take_session_cookie
    r = await http.get("/v1/auth/oidc/callback", params=params)
    assert r.status_code == 302, r.text
    f = fragment(r.headers["location"])
    assert "token" not in f
    if f.get("ok") == "1":
        f["token"] = take_session_cookie(r, http)
    return f


def person(email, groups=(), **extra):
    return {"email": email, "email_verified": True, "groups": list(groups), **extra}


async def sign_in(w, email, groups=(), **extra) -> dict:
    loc = await start(w["http"], w["workspace"])
    assert loc.startswith(w["issuer"] + "/authorize?"), loc
    q = dict(parse_qsl(urlsplit(loc).query))
    assert q["code_challenge_method"] == "S256" and q["nonce"] and q["state"] and q["client_id"] == CLIENT_ID
    params = await idp_login(loc, email.lower().split("@")[0], person(email, groups, **extra))
    return await callback(w["http"], params)


async def me(http, token):
    return await http.get("/v1/me", headers=bearer(token))


# ---------------------------------------------------------------- happy path, provisioning, groups

async def test_round_trip_provisions_member_and_replaces_groups(world):
    w = world
    f = await sign_in(w, "Dana@Acme.test", ["finance", "eng"])
    assert f["token"].startswith("ass_") and f["return_to"] == "/chat"
    r = await me(w["http"], f["token"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["email"] == "dana@acme.test" and body["role"] == "member" and body["auth"] == "session"
    assert body["session_expires_at"] is not None
    assert {"group:finance", "group:eng"} <= set(body["principals"])
    # the next sign-in replaces the groups with the claim's
    f2 = await sign_in(w, "dana@acme.test", ["ops"])
    p = set((await me(w["http"], f2["token"])).json()["principals"])
    assert "group:ops" in p and "group:finance" not in p and "group:eng" not in p
    # the older session still works and sees the new groups (groups are expanded per request)
    assert "group:ops" in set((await me(w["http"], f["token"])).json()["principals"])
    async with db.system_conn() as conn:
        n = await (await conn.execute("SELECT count(*) AS n FROM app_user WHERE tenant_id = %s AND email = %s",
                                      (w["tid"], "dana@acme.test"))).fetchone()
        ses = await (await conn.execute(
            "SELECT kind, scopes, expires_at - created_at AS ttl FROM api_key WHERE key_hash = %s",
            (hash_key(f["token"]),))).fetchone()
    assert n["n"] == 1
    assert ses["kind"] == "session" and list(ses["scopes"]) == ["*"]
    assert abs(ses["ttl"].total_seconds() - 12 * 3600) < 60


async def test_first_sso_user_of_tenant_without_admin_becomes_admin(http, monkeypatch):
    monkeypatch.setattr(settings(), "admin_token", "op-secret")
    op = bearer("op-secret")
    name = f"t-{uuid.uuid4().hex[:10]}"
    m = await bootstrap(name, "member-only@acme.test", [], role="member")  # a tenant with no admin
    issuer = f"{IDP}/t{uuid.uuid4().hex[:10]}"
    try:
        r = await http.put(f"/v1/operator/tenants/{m['tenant_id']}/sso", headers=op,
                           json={"issuer": issuer, "client_id": CLIENT_ID, "enabled": True})
        assert r.status_code == 200, r.text
        assert (await http.get(f"/v1/operator/tenants/{m['tenant_id']}/sso", headers=op)).json()["enabled"] is True
        w = {"http": http, "workspace": name, "issuer": issuer}
        first = await sign_in(w, "first@acme.test")
        second = await sign_in(w, "second@acme.test")
        assert (await me(http, first["token"])).json()["role"] == "admin"
        assert (await me(http, second["token"])).json()["role"] == "member"
        # the pre-existing member keeps their role when they sign in with SSO
        again = await sign_in(w, "member-only@acme.test")
        assert (await me(http, again["token"])).json()["role"] == "member"
    finally:
        async with db.system_conn() as conn:
            await conn.execute("DELETE FROM tenant WHERE name = %s", (name,))


# ---------------------------------------------------------------- state, nonce, issuer, audience

async def test_bad_state_is_rejected(world):
    f = await callback(world["http"], {"code": "whatever", "state": "not-a-state-we-issued"})
    assert f["error"] == "invalid_state" and "token" not in f
    f = await callback(world["http"], {"code": "whatever"})
    assert f["error"] == "invalid_state"


async def test_replayed_state_is_rejected(world):
    w = world
    loc = await start(w["http"], w["workspace"])
    params = await idp_login(loc, "eve", person("eve@acme.test"))
    assert "token" in await callback(w["http"], params)
    f = await callback(w["http"], params)  # same code + state again
    assert f["error"] == "invalid_state"


async def test_state_expires(world):
    w = world
    loc = await start(w["http"], w["workspace"])
    state = dict(parse_qsl(urlsplit(loc).query))["state"]
    ttl = await runlog.client().ttl(sso.STATE_PREFIX + hash_key(state))
    assert 0 < ttl <= settings().sso_state_ttl_s
    await runlog.client().delete(sso.STATE_PREFIX + hash_key(state))  # what expiry does
    params = await idp_login(loc, "eve", person("eve@acme.test"))
    assert (await callback(w["http"], params))["error"] == "invalid_state"


async def test_wrong_nonce_is_rejected(world):
    w = world
    loc = await start(w["http"], w["workspace"])
    state = dict(parse_qsl(urlsplit(loc).query))["state"]
    key = sso.STATE_PREFIX + hash_key(state)
    rec = json.loads(await runlog.client().get(key))
    rec["nonce"] = "some-other-nonce"  # the IdP will echo the original nonce
    await runlog.client().set(key, json.dumps(rec), ex=60)
    params = await idp_login(loc, "eve", person("eve@acme.test"))
    f = await callback(w["http"], params)
    assert f["error"] == "token_invalid" and "nonce" in f["message"]


async def test_token_from_another_issuer_is_rejected(world, monkeypatch):
    """The token endpoint hands back an ID token minted by a different issuer (signed with its key)."""
    w = world
    other = f"{IDP}/other{uuid.uuid4().hex[:6]}"
    loc = await start(w["http"], w["workspace"])
    nonce = dict(parse_qsl(urlsplit(loc).query))["nonce"]
    foreign_url = loc.replace(w["issuer"], other, 1)  # same client id, same nonce, other issuer
    fp = await idp_login(foreign_url, "eve", person("eve@acme.test"))
    meta = await sso.discovery(other)
    cfg = sso.OidcConfig(tenant_id=uuid.uuid4(), issuer=other, client_id=CLIENT_ID, client_secret_enc=None,
                         groups_claim="groups", allowed_domains=[], enabled=True)
    real_exchange = sso.exchange_code
    foreign = None

    async def fake_exchange(_meta, _cfg, code, verifier):
        nonlocal foreign
        foreign = await real_exchange(meta, cfg, fp["code"], verifier)
        return foreign

    monkeypatch.setattr(sso, "exchange_code", fake_exchange)
    params = await idp_login(loc, "eve", person("eve@acme.test"))
    f = await callback(w["http"], params)
    assert foreign is not None and nonce
    assert f["error"] == "token_invalid", f


async def test_token_for_another_audience_is_rejected(http, tenant_factory):
    """The mock's `wrongaud` issuer always sets aud=some-other-client (deploy/mock-oidc.json)."""
    admin = await tenant_factory("boss@acme.test")
    w = {"http": http, "admin": bearer(admin["api_key"]), "workspace": admin["tenant"], "issuer": f"{IDP}/wrongaud"}
    await configure(w)
    loc = await start(http, w["workspace"])
    params = await idp_login(loc, "eve", person("eve@acme.test"))
    f = await callback(http, params)
    assert f["error"] == "token_invalid" and "Audience" in f["message"]


# ---------------------------------------------------------------- claims policy

async def test_domain_not_allowed_and_unverified_email(world):
    w = world
    await configure(w, allowed_domains=["Acme.test", "@corp.test"])
    assert (await w["http"].get("/v1/tenant/sso", headers=w["admin"])).json()["allowed_domains"] == \
        ["acme.test", "corp.test"]
    f = await sign_in(w, "mallory@evil.test")
    assert f["error"] == "domain_not_allowed"
    f = await sign_in(w, "ok@corp.test")
    assert "token" in f
    f = await sign_in(w, "unverified@acme.test", email_verified=False)
    assert f["error"] == "email_unverified"
    loc = await start(w["http"], w["workspace"])
    params = await idp_login(loc, "noemail", {"groups": ["x"]})
    assert (await callback(w["http"], params))["error"] == "email_missing"
    async with db.system_conn() as conn:
        rows = await (await conn.execute(
            "SELECT email FROM app_user WHERE tenant_id = %s AND email IN ('mallory@evil.test', "
            "'unverified@acme.test')", (w["tid"],))).fetchall()
    assert rows == []


async def test_start_errors_redirect_to_web(http, world):
    f = fragment(await start(http, "no-such-workspace-xyz"))
    assert f["error"] == "workspace_not_found"
    await configure(world, enabled=False)
    f = fragment(await start(http, world["workspace"]))
    assert f["error"] == "sso_not_configured"


async def test_return_to_must_be_a_local_path(world):
    w = world
    for bad, want in (("//evil.example/x", "/chat"), ("https://evil.example", "/chat"), ("/search?q=1", "/search?q=1")):
        loc = await start(w["http"], w["workspace"], return_to=bad)
        params = await idp_login(loc, "eve", person("eve@acme.test"))
        assert (await callback(w["http"], params))["return_to"] == want


# ---------------------------------------------------------------- sessions

async def test_sessions_expire_list_revoke_and_stay_out_of_keys(world):
    w = world
    f = await sign_in(w, "sam@acme.test")
    h = bearer(f["token"])
    keys = (await w["http"].get("/v1/keys", headers=h)).json()
    assert keys == []  # sessions are not API keys
    ses = (await w["http"].get("/v1/auth/sessions", headers=h)).json()
    assert len(ses) == 1 and ses[0]["current"] is True and ses[0]["prefix"].startswith("ass_")
    users = (await w["http"].get("/v1/tenant/users", headers=w["admin"])).json()
    assert next(u for u in users if u["email"] == "sam@acme.test")["keys"] == 0
    # a session cannot be revoked through /v1/keys
    assert (await w["http"].delete(f"/v1/keys/{ses[0]['id']}", headers=h)).status_code == 404

    # expiry: 401 session_expired, distinct from an unknown key
    async with db.system_conn() as conn:
        await conn.execute("UPDATE api_key SET expires_at = now() - interval '1 second' WHERE key_hash = %s",
                           (hash_key(f["token"]),))
    r = await me(w["http"], f["token"])
    assert r.status_code == 401 and r.json()["error"]["code"] == "session_expired"
    r = await me(w["http"], "ass_" + "x" * 43)
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"

    # revoke one session from another; sign out revokes the current one
    a, b = await sign_in(w, "sam@acme.test"), await sign_in(w, "sam@acme.test")
    listed = (await w["http"].get("/v1/auth/sessions", headers=bearer(a["token"]))).json()
    assert len(listed) == 2  # the expired one is not listed
    other = next(s for s in listed if not s["current"])
    assert (await w["http"].delete(f"/v1/auth/sessions/{other['id']}", headers=bearer(a["token"]))).status_code == 204
    assert (await me(w["http"], b["token"])).status_code == 401
    assert (await w["http"].post("/v1/auth/signout", headers=bearer(a["token"]))).status_code == 204
    assert (await me(w["http"], a["token"])).status_code == 401
    # signout with an API key is a no-op
    assert (await w["http"].post("/v1/auth/signout", headers=w["admin"])).status_code == 204
    assert (await w["http"].get("/v1/me", headers=w["admin"])).status_code == 200


async def test_removing_the_user_ends_their_sessions(world):
    w = world
    f = await sign_in(w, "gone@acme.test")
    uid = (await me(w["http"], f["token"])).json()["user_id"]
    assert (await w["http"].delete(f"/v1/tenant/users/{uid}", headers=w["admin"])).status_code == 204
    assert (await me(w["http"], f["token"])).status_code == 401


# ---------------------------------------------------------------- secrets and config API

async def test_client_secret_is_encrypted_and_never_returned(world, monkeypatch):
    w = world
    secret = "s3cr3t-" + uuid.uuid4().hex
    out = await configure(w, client_secret=secret, allowed_domains=["acme.test"])
    seen = [json.dumps(out)]
    assert out["client_secret_set"] is True and out["redirect_uri"].endswith("/v1/auth/oidc/callback")
    for path in ("/v1/tenant/sso",):
        r = await w["http"].get(path, headers=w["admin"])
        seen.append(r.text)
    seen.append((await w["http"].post("/v1/tenant/sso/test", headers=w["admin"])).text)
    monkeypatch.setattr(settings(), "admin_token", "op-secret")
    seen.append((await w["http"].get(f"/v1/operator/tenants/{w['tid']}/sso", headers=bearer("op-secret"))).text)
    # PUT without client_secret keeps it; the confidential client still signs in (sent with HTTP Basic)
    kept = await configure(w, allowed_domains=["acme.test"])
    seen.append(json.dumps(kept))
    assert kept["client_secret_set"] is True
    f = await sign_in(w, "conf@acme.test")
    assert "token" in f
    seen.append(json.dumps(f))
    seen.append((await w["http"].get("/openapi.json")).text)
    assert not any(secret in s for s in seen)
    async with db.system_conn() as conn:
        row = await (await conn.execute("SELECT client_secret_enc FROM tenant_oidc WHERE tenant_id = %s",
                                        (w["tid"],))).fetchone()
    assert secret not in row["client_secret_enc"]
    assert row["client_secret_enc"].startswith("as2:")  # envelope format
    assert await sso.decrypt_secret(w["tid"], row["client_secret_enc"]) == secret
    with pytest.raises(sso.SsoError):  # bound to the tenant: useless if copied to another tenant's row
        await sso.decrypt_secret(uuid.uuid4(), row["client_secret_enc"])
    # "" removes it
    assert (await configure(w, client_secret=""))["client_secret_set"] is False


async def test_config_validation_and_access(world, tenant_factory):
    w = world
    r = await w["http"].put("/v1/tenant/sso", headers=w["admin"],
                            json={"issuer": "http://idp.example.com", "client_id": "x"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_issuer"
    r = await w["http"].put("/v1/tenant/sso", headers=w["admin"],
                            json={"issuer": "https://10.0.0.5/realm", "client_id": "x"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_issuer"
    member = await bootstrap(w["workspace"], "plain@acme.test", [])
    assert (await w["http"].get("/v1/tenant/sso", headers=bearer(member["api_key"]))).status_code == 403
    # another tenant's admin sees only their own (empty) config
    other = await tenant_factory("boss@other.test")
    got = (await w["http"].get("/v1/tenant/sso", headers=bearer(other["api_key"]))).json()
    assert got["configured"] is False and got["issuer"] is None
    assert (await w["http"].delete("/v1/tenant/sso", headers=w["admin"])).status_code == 204
    assert (await w["http"].get("/v1/tenant/sso", headers=w["admin"])).json()["configured"] is False
    r = await w["http"].post("/v1/tenant/sso/test", headers=w["admin"])
    assert r.status_code == 404 and r.json()["error"]["code"] == "sso_not_configured"


async def test_connection_test_reports_checks(world):
    w = world
    r = await w["http"].post("/v1/tenant/sso/test", headers=w["admin"])
    body = r.json()
    assert r.status_code == 200 and body["ok"] is True, body
    assert [c["name"] for c in body["checks"]] == ["discovery", "issuer_match", "jwks", "code_flow"]
    r = await w["http"].post("/v1/tenant/sso/test", headers=w["admin"], json={"issuer": "http://localhost:1/nope"})
    body = r.json()
    assert r.status_code == 200 and body["ok"] is False and body["checks"][0]["name"] == "discovery"


# ---------------------------------------------------------------- audit

async def test_sign_in_is_audited_and_snapshot_survives_user_deletion(world):
    w = world
    f = await sign_in(w, "temp@acme.test")
    uid = (await me(w["http"], f["token"])).json()["user_id"]
    await w["http"].post("/v1/search", headers=bearer(f["token"]), json={"objective": "anything"})
    assert (await w["http"].delete(f"/v1/tenant/users/{uid}", headers=w["admin"])).status_code == 204
    await audit.drain()
    page = (await w["http"].get(f"/v1/tenant/audit?user_id={uid}", headers=w["admin"])).json()
    actions = {r["action"] for r in page["items"]}
    assert "sign_in" in actions and "search" in actions
    assert all(r["actor_email"] == "temp@acme.test" and r["actor_label"] for r in page["items"])
    rows = (await w["http"].get(f"/v1/tenant/audit?action=sign_in&user_id={uid}", headers=w["admin"])).json()
    assert len(rows["items"]) == 1 and rows["items"][0]["key_id"]
    csv = (await w["http"].get(f"/v1/tenant/audit.csv?user_id={uid}", headers=w["admin"])).text
    assert "temp@acme.test" in csv and "actor_label" in csv.splitlines()[0]


async def test_same_email_with_a_different_subject_is_refused(world):
    w = world
    assert "token" in await sign_in(w, "pat@acme.test")  # binds subject "pat"
    loc = await start(w["http"], w["workspace"])
    params = await idp_login(loc, "impostor", person("pat@acme.test"))
    assert (await callback(w["http"], params))["error"] == "account_conflict"
