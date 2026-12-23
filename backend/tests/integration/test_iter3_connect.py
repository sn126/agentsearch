"""Connect framework: manifests, diagnostics, secrets at
rest, the OAuth connect flow against the dev OAuth server (mock-oauth2-server, http://localhost:8085), refresh failure
-> needs_reauth + alert, and "ask your admin" handoffs. Real Postgres, Valkey and connector subprocesses; the Google
APIs are never called (connector diagnostics that would reach Google are faked at the service boundary)."""
import json
import logging
import os
import uuid
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from agentsearch import audit, db, oauth_broker, runlog
from agentsearch.api.app import create_app
from agentsearch.auth import hash_key
from agentsearch.config import settings
from agentsearch.connectors import secrets, service
from agentsearch.connectors.runner import run_op
from agentsearch.tasks.activity import ApplicationError
from agentsearch.workflows import connector_sync

pytestmark = pytest.mark.integration
IDP = os.environ.get("AS_TEST_OIDC_URL", "http://localhost:8085")  # scripts/ci runs its own mock-oidc
SA = {"type": "service_account", "client_email": "sa@proj-1.iam.gserviceaccount.com", "project_id": "proj-1",
      "client_id": "1122334455", "private_key_id": "kid1",
      "private_key": "-----BEGIN PRIVATE KEY-----\nSECRETSECRETSECRET\n-----END PRIVATE KEY-----\n"}


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
async def http():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        yield c
    await audit.drain()


@pytest.fixture
async def world(http, tenant_factory):
    admin = await tenant_factory("boss@acme.test")
    member = await tenant_factory("mia@acme.test", tenant=admin["tenant"])
    return {"http": http, "admin": bearer(admin["api_key"]), "member": bearer(member["api_key"]),
            "tid": admin["tenant_id"], "uid": admin["user_id"], "workspace": admin["tenant"]}


@pytest.fixture
def fake_google(monkeypatch):
    """Connector diagnostics as if Google answered: every check ok unless `state["fail"]` names one."""
    state: dict = {"fail": None, "calls": []}

    async def fake_run_op(kind, op, payload, timeout=None):
        if kind != "gdrive" or op != "diagnose":
            return await run_op(kind, op, payload, timeout)
        state["calls"].append(payload["config"])
        oauth = "access_token" in payload["config"]
        ids = ["token", "drive_api"] if oauth else ["key_format", "token", "drive_api", "shared_drive"]
        out, stopped = [], False
        for i in ids:
            st = "skipped" if stopped else ("fail" if i == state["fail"] else "ok")
            stopped = stopped or st == "fail"
            out.append({"type": "diagnostic", "id": i, "label": i, "status": st, "message": f"{i} {st}"})
        return out

    monkeypatch.setattr(service, "run_op", fake_run_op)
    return state


@pytest.fixture
def mock_provider(monkeypatch):
    try:
        httpx.get(f"{IDP}/default/.well-known/openid-configuration", timeout=2).raise_for_status()
    except Exception:
        pytest.skip("mock OAuth server not running (docker compose -f deploy/compose.yaml up -d mock-oidc)")
    s = settings()
    monkeypatch.setattr(s, "oauth_mock_issuer", f"{IDP}/c{uuid.uuid4().hex[:10]}")
    monkeypatch.setattr(s, "oauth_provider_overrides", "google=mock")
    monkeypatch.setattr(s, "oauth_google_client_id", None)
    return s.oauth_mock_issuer


async def stored_config(cid) -> dict:
    async with db.system_conn() as conn:
        r = await (await conn.execute("SELECT config FROM connector WHERE id = %s", (cid,))).fetchone()
    return r["config"]


async def create_gdrive(w, name="drive", **cfg) -> dict:
    body = {"kind": "gdrive", "name": name, "schedule_cron": "",
            "config": {"service_account_json": json.dumps(SA), "impersonate": "boss@acme.test", **cfg}}
    r = await w["http"].post("/v1/connectors", headers=w["admin"], json=body)
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------- manifests and build check

async def test_kinds_serve_manifests_and_provider_availability(world, monkeypatch):
    s = settings()
    monkeypatch.setattr(s, "oauth_google_client_id", None)
    monkeypatch.setattr(s, "oauth_mock_issuer", None)
    r = await world["http"].get("/v1/connectors/kinds", headers=world["member"])  # connectors:read is enough
    assert r.status_code == 200, r.text
    kinds = {k["kind"]: k for k in r.json()["kinds"]}
    assert set(kinds) == {"files", "gdrive", "sharepoint", "smb"}
    sp, smb = kinds["sharepoint"], kinds["smb"]
    assert [x["id"] for x in sp["methods"]] == ["certificate", "secret"]
    assert next(f for f in sp["methods"][0]["fields"] if f["key"] == "certificate_pem")["type"] == "file"
    assert {f["key"] for f in smb["methods"][0]["fields"] if f["type"] == "secret"} == {"password", "ldap_password"}
    g = kinds["gdrive"]
    assert g["title"] == "Google Drive" and [x["id"] for x in g["methods"]] == ["oauth", "credentials"]
    oauth = g["methods"][0]
    assert oauth["available"] is False and oauth["unavailable_reason"] == "operator_not_configured"
    cred = g["methods"][1]
    key = next(f for f in cred["fields"] if f["key"] == "service_account_json")
    assert key["type"] == "file" and key["how_to_get"]["steps"][0]["url"] == \
        "https://console.cloud.google.com/projectcreate"
    assert cred["handoff"]["values"] == ["service_account_json.client_id", "@scopes"]
    assert "available" not in cred
    monkeypatch.setattr(s, "oauth_google_client_id", "deployment-client")
    r = await world["http"].get("/v1/connectors/kinds", headers=world["member"])
    oauth = next(k for k in r.json()["kinds"] if k["kind"] == "gdrive")["methods"][0]
    assert oauth["available"] is True and "unavailable_reason" not in oauth
    assert "deployment-client" not in r.text  # the deployment's client is never shown to tenants


async def test_build_check_oauth_providers_are_known():
    """Build check, backend half: every oauth method names a provider the backend registry knows."""
    for kind in ("files", "gdrive"):
        spec = (await run_op(kind, "spec", {}))[0]
        for meth in spec["manifest"]["methods"]:
            if meth["id"] == "oauth" or meth.get("provider"):
                assert meth.get("provider") in oauth_broker.KNOWN_PROVIDERS, (kind, meth["id"])
                assert meth.get("scopes"), (kind, meth["id"])
    assert set(oauth_broker.registry()) == set(oauth_broker.KNOWN_PROVIDERS)


# ---------------------------------------------------------------- diagnostics

async def test_dry_run_diagnose_real_connectors(world, tmp_path):
    w = world
    r = await w["http"].post("/v1/connectors/diagnose", headers=w["admin"], json={
        "kind": "gdrive", "method": "credentials",
        "config": {"service_account_json": json.dumps({"type": "authorized_user"}), "impersonate": "a@x.test"}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert [(d["id"], d["status"]) for d in body["diagnostics"]] == [
        ("key_format", "fail"), ("token", "skipped"), ("drive_api", "skipped"), ("shared_drive", "skipped")]
    assert body["diagnostics"][0]["fix"]["url"].startswith("https://console.cloud.google.com/")
    # files: an approved folder passes; a folder outside the approved roots fails as a diagnostic
    from support import allow_file_roots
    await allow_file_roots(w["tid"], tmp_path)
    (tmp_path / "a.md").write_text("x")
    r = await w["http"].post("/v1/connectors/diagnose", headers=w["admin"],
                             json={"kind": "files", "method": "path", "config": {"root": str(tmp_path)}})
    assert r.json()["ok"] is True and r.json()["diagnostics"][0]["message"] == "1 files"
    r = await w["http"].post("/v1/connectors/diagnose", headers=w["admin"],
                             json={"kind": "files", "method": "path", "config": {"root": "/etc"}})
    assert r.json()["ok"] is False and r.json()["diagnostics"][0]["status"] == "fail"
    # errors: unknown method, oauth has no dry run, server-set keys, members
    for body, code in [({"kind": "gdrive", "method": "nope", "config": {}}, "unknown_method"),
                       ({"kind": "gdrive", "method": "oauth", "config": {}}, "invalid_method"),
                       ({"kind": "gdrive", "method": "credentials", "config": {"access_token": "x"}},
                        "invalid_config")]:
        r = await w["http"].post("/v1/connectors/diagnose", headers=w["admin"], json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == code, r.text
    r = await w["http"].post("/v1/connectors/diagnose", headers=w["member"],
                             json={"kind": "files", "method": "path", "config": {}})
    assert r.status_code == 403


async def test_create_failure_carries_diagnostics(world, fake_google):
    fake_google["fail"] = "token"
    r = await world["http"].post("/v1/connectors", headers=world["admin"], json={
        "kind": "gdrive", "name": "d", "schedule_cron": "",
        "config": {"service_account_json": json.dumps(SA), "impersonate": "boss@acme.test"}})
    assert r.status_code == 400
    err = r.json()["error"]
    assert err["code"] == "invalid_config" and err["message"] == "token fail"
    assert [d["status"] for d in err["details"]["diagnostics"]] == ["ok", "fail", "skipped", "skipped"]
    async with db.system_conn() as conn:
        n = await (await conn.execute("SELECT count(*) AS n FROM connector WHERE tenant_id = %s",
                                      (world["tid"],))).fetchone()
    assert n["n"] == 0


# ---------------------------------------------------------------- secrets at rest

async def test_secrets_encrypted_at_rest_and_masked(world, fake_google):
    w = world
    c = await create_gdrive(w)
    assert c["config"]["service_account_json"] == "***" and c["config"]["impersonate"] == "boss@acme.test"
    raw = await stored_config(c["id"])
    assert secrets.is_sealed(raw["service_account_json"])
    assert "SECRETSECRET" not in json.dumps(raw) and "1122334455" not in json.dumps(raw)
    assert json.loads((await secrets.unseal(w["tid"], raw))["service_account_json"]) == SA
    # the connector process got the decrypted key
    assert json.loads(fake_google["calls"][-1]["service_account_json"]) == SA
    lst = (await w["http"].get("/v1/connectors", headers=w["member"])).json()["connectors"]
    assert lst[0]["config"]["service_account_json"] == "***" and "SECRETSECRET" not in json.dumps(lst)
    # PATCH with the mask keeps the stored secret; the check runs on the decrypted value
    r = await w["http"].patch(f"/v1/connectors/{c['id']}", headers=w["admin"],
                              json={"config": {"service_account_json": "***", "impersonate": "it@acme.test"}})
    assert r.status_code == 200, r.text
    assert json.loads(fake_google["calls"][-1]["service_account_json"]) == SA
    raw2 = await stored_config(c["id"])
    assert raw2["service_account_json"] == raw["service_account_json"] and raw2["impersonate"] == "it@acme.test"
    # the client can never set server-side keys
    r = await w["http"].patch(f"/v1/connectors/{c['id']}", headers=w["admin"],
                              json={"config": {"service_account_json": {"__enc": "forged"}, "impersonate": "x"}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_config"
    r = await w["http"].post("/v1/connectors", headers=w["admin"], json={
        "kind": "gdrive", "name": "x", "schedule_cron": "", "config": {"oauth": {"refresh_token": "x"}}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_config"


async def test_no_secret_key_refuses_secret_connectors(world, fake_google, monkeypatch, tmp_path):
    monkeypatch.setattr(settings(), "kms_local_keyset_file", None)
    monkeypatch.setattr(settings(), "kms_local_keyset", None)
    r = await world["http"].post("/v1/connectors", headers=world["admin"], json={
        "kind": "gdrive", "name": "d", "schedule_cron": "",
        "config": {"service_account_json": json.dumps(SA), "impersonate": "boss@acme.test"}})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "secret_key_missing" and "AS_KMS_KEK_URI" in r.json()["error"]["message"]
    assert fake_google["calls"] == []  # refused before the key was sent anywhere
    # connectors without secrets still work
    from support import allow_file_roots
    await allow_file_roots(world["tid"], tmp_path)
    r = await world["http"].post("/v1/connectors", headers=world["admin"], json={
        "kind": "files", "name": "f", "schedule_cron": "", "config": {"root": str(tmp_path)}})
    assert r.status_code == 201, r.text


async def test_0008_connector_secrets_migration_is_idempotent(world):
    cid = uuid.uuid4()
    async with db.system_conn() as conn:
        await conn.execute(
            "INSERT INTO connector (id, tenant_id, kind, name, config) VALUES (%s, %s, 'gdrive', 'legacy', %s)",
            (cid, world["tid"], json.dumps({"service_account_json": json.dumps(SA), "impersonate": "a@x.test"})))
    first = await secrets.encrypt_existing()
    assert first["encrypted"] >= 1
    raw = await stored_config(cid)
    assert secrets.is_sealed(raw["service_account_json"]) and raw["impersonate"] == "a@x.test"
    assert json.loads((await secrets.unseal(world["tid"], raw))["service_account_json"]) == SA
    await secrets.encrypt_existing()
    assert await stored_config(cid) == raw  # sealed values are left alone


# ---------------------------------------------------------------- OAuth connect

async def idp_login(auth_url: str, email: str) -> dict:
    async with httpx.AsyncClient(timeout=10) as b:
        r = await b.post(auth_url, data={"username": email.split("@")[0],
                                         "claims": json.dumps({"email": email, "email_verified": True})})
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith(oauth_broker.redirect_uri()), loc
    return dict(parse_qsl(urlsplit(loc).query))


async def start(w, **body) -> str:
    r = await w["http"].post("/v1/connectors/oauth/start", headers=w["admin"],
                             json={"kind": "gdrive", "schedule_cron": "", **body})
    assert r.status_code == 200, r.text
    return r.json()["authorize_url"]


async def callback(http, params: dict) -> dict:
    r = await http.get("/v1/connectors/oauth/callback", params=params)
    assert r.status_code == 302, r.text
    assert r.headers["cache-control"] == "no-store"
    u = urlsplit(r.headers["location"])
    assert f"{u.scheme}://{u.netloc}{u.path}" == settings().web_url.rstrip("/") + "/connectors", u
    q = dict(parse_qsl(u.query))
    assert set(q) <= {"connected", "connect_error"} and not u.fragment
    return q


async def connect(w, email="boss@gmail.test", **body) -> dict:
    loc = await start(w, name="My Drive", **body)
    return await callback(w["http"], await idp_login(loc, email))


async def test_oauth_connect_end_to_end(world, mock_provider, fake_google, caplog):
    caplog.set_level(logging.DEBUG)
    w = world
    loc = await start(w, name="My Drive")
    u = urlsplit(loc)
    assert loc.startswith(mock_provider + "/authorize?")
    q = dict(parse_qsl(u.query))
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) >= 43 and q["state"]
    assert q["redirect_uri"] == settings().public_api_url.rstrip("/") + "/v1/connectors/oauth/callback"
    assert q["client_id"] == settings().oauth_mock_client_id
    assert "https://www.googleapis.com/auth/drive.readonly" in q["scope"].split()
    rec = json.loads(await runlog.client().get(oauth_broker.STATE_PREFIX + hash_key(q["state"])))
    assert rec["tenant_id"] == w["tid"] and rec["user_id"] == w["uid"] and rec["name"] == "My Drive"
    assert 0 < await runlog.client().ttl(oauth_broker.STATE_PREFIX + hash_key(q["state"])) <= 600
    params = await idp_login(loc, "Boss@Gmail.test")
    out = await callback(w["http"], params)
    cid = out["connected"]
    raw = await stored_config(cid)
    assert set(raw) == {"oauth", "account_email"} and secrets.is_sealed(raw["oauth"])
    assert raw["account_email"] == "boss@gmail.test"
    grant = (await secrets.unseal(w["tid"], raw))["oauth"]
    assert grant["provider"] == "mock" and grant["account_email"] == "boss@gmail.test" and grant["refresh_token"]
    assert grant["scopes"]
    # diagnose ran with an access token only
    assert set(fake_google["calls"][-1]) == {"access_token"}
    # the connector is listed, masked, active
    c = next(x for x in (await w["http"].get("/v1/connectors", headers=w["admin"])).json()["connectors"]
             if x["id"] == cid)
    assert c["status"] == "active" and c["config"] == {"oauth": "***", "account_email": "boss@gmail.test"}
    assert c["name"] == "My Drive"
    # a config edit keeps the grant and the server's account_email, whatever the client sends
    r = await w["http"].patch(f"/v1/connectors/{cid}", headers=w["admin"],
                              json={"config": {"oauth": "***", "account_email": "evil@x.test", "drive_id": "d1"}})
    assert r.status_code == 200, r.text
    assert r.json()["config"] == {"oauth": "***", "account_email": "boss@gmail.test", "drive_id": "d1"}
    raw = await stored_config(cid)
    # audited, without tokens
    async with db.system_conn() as conn:
        a = await (await conn.execute("SELECT action, query, actor_user_id FROM access_log WHERE tenant_id = %s "
                                      "AND action IN ('connector_connected', 'connector_reauth', 'connector_disconnected')", (w["tid"],))).fetchall()
    assert [x["action"] for x in a] == ["connector_connected"] and str(a[0]["actor_user_id"]) == w["uid"]
    assert grant["refresh_token"] not in a[0]["query"]
    # the state works once
    assert (await callback(w["http"], params))["connect_error"] == "invalid_state"
    # the worker gets an access token, never the refresh token
    rt = await service.runtime_config(w["tid"], {"id": cid, "kind": "gdrive", "name": "My Drive", "config": raw})
    assert set(rt) == {"access_token", "drive_id"} and rt["access_token"] != grant["refresh_token"]
    # no token value in any log line
    assert grant["refresh_token"] not in caplog.text and rt["access_token"] not in caplog.text
    # the app's own log lines do not carry the authorization code either (the test client's request log does)
    assert not [r for r in caplog.records if r.name.startswith("agentsearch") and params["code"] in r.getMessage()]


async def test_oauth_error_codes(world, mock_provider, fake_google, monkeypatch):
    w = world
    # provider error: access_denied
    loc = await start(w, name="d")
    state = dict(parse_qsl(urlsplit(loc).query))["state"]
    assert (await callback(w["http"], {"state": state, "error": "access_denied"}))["connect_error"] == "access_denied"
    # bad / missing state
    assert (await callback(w["http"], {"code": "x", "state": "nope"}))["connect_error"] == "invalid_state"
    assert (await callback(w["http"], {"code": "x"}))["connect_error"] == "invalid_state"
    # PKCE: a verifier that does not match the challenge fails the exchange
    loc = await start(w, name="d")
    key = oauth_broker.STATE_PREFIX + hash_key(dict(parse_qsl(urlsplit(loc).query))["state"])
    rec = json.loads(await runlog.client().get(key))
    await runlog.client().set(key, json.dumps({**rec, "code_verifier": "x" * 64}), ex=60)
    assert (await callback(w["http"], await idp_login(loc, "a@b.test")))["connect_error"] == "exchange_failed"
    # diagnose fails: nothing is created
    fake_google["fail"] = "drive_api"
    assert (await connect(w))["connect_error"] == "diagnose_failed"
    fake_google["fail"] = None
    # no refresh token granted
    real = oauth_broker.exchange_code

    async def no_refresh(*a, **k):
        t = await real(*a, **k)
        t.pop("refresh_token", None)
        return t

    monkeypatch.setattr(oauth_broker, "exchange_code", no_refresh)
    assert (await connect(w))["connect_error"] == "no_refresh_token"
    async with db.system_conn() as conn:
        n = await (await conn.execute("SELECT count(*) AS n FROM connector WHERE tenant_id = %s",
                                      (w["tid"],))).fetchone()
    assert n["n"] == 0
    # start errors
    r = await w["http"].post("/v1/connectors/oauth/start", headers=w["admin"], json={"kind": "gdrive"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    r = await w["http"].post("/v1/connectors/oauth/start", headers=w["admin"], json={"kind": "files", "name": "x"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "oauth_not_supported"
    r = await w["http"].post("/v1/connectors/oauth/start", headers=w["member"], json={"kind": "gdrive", "name": "x"})
    assert r.status_code == 403
    monkeypatch.setattr(settings(), "oauth_mock_issuer", None)
    r = await w["http"].post("/v1/connectors/oauth/start", headers=w["admin"], json={"kind": "gdrive", "name": "x"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "oauth_not_configured"
    assert "has not set up Google sign-in" in r.json()["error"]["message"]


async def test_wrong_tenant_state_is_rejected(world, tenant_factory, mock_provider, fake_google):
    w = world
    other = await tenant_factory("eve@evil.test")
    cid = uuid.uuid4()
    async with db.system_conn() as conn:
        await conn.execute("INSERT INTO connector (id, tenant_id, kind, name, config) VALUES (%s, %s, 'gdrive', "
                           "'theirs', '{}')", (cid, other["tenant_id"]))
    # starting a reconnect of another tenant's connector is a 404 ...
    r = await w["http"].post("/v1/connectors/oauth/start", headers=w["admin"],
                             json={"kind": "gdrive", "connector_id": str(cid)})
    assert r.status_code == 404
    # ... and a state record pointing at it (tampered) is rejected at the callback, leaving it untouched
    loc = await start(w, name="mine")
    key = oauth_broker.STATE_PREFIX + hash_key(dict(parse_qsl(urlsplit(loc).query))["state"])
    rec = json.loads(await runlog.client().get(key))
    await runlog.client().set(key, json.dumps({**rec, "connector_id": str(cid)}), ex=60)
    assert (await callback(w["http"], await idp_login(loc, "a@b.test")))["connect_error"] == "invalid_state"
    assert await stored_config(cid) == {}
    # a state whose user is not an admin of the bound tenant is rejected too
    loc = await start(w, name="mine")
    key = oauth_broker.STATE_PREFIX + hash_key(dict(parse_qsl(urlsplit(loc).query))["state"])
    rec = json.loads(await runlog.client().get(key))
    await runlog.client().set(key, json.dumps({**rec, "tenant_id": other["tenant_id"]}), ex=60)
    assert (await callback(w["http"], await idp_login(loc, "a@b.test")))["connect_error"] == "invalid_state"


async def test_refresh_failure_needs_reauth_alert_and_reconnect(world, mock_provider, fake_google):
    w = world
    cid = (await connect(w))["connected"]
    raw = await stored_config(cid)
    grant = (await secrets.unseal(w["tid"], raw))["oauth"]
    # the provider forgets the grant: the stored refresh token is refused (invalid_grant)
    bogus = await secrets.seal(w["tid"], {"oauth": {**grant, "refresh_token": "revoked-" + uuid.uuid4().hex}}, {"oauth"})
    async with db.system_conn() as conn:
        await conn.execute("UPDATE connector SET config = %s WHERE id = %s", (json.dumps(bogus), cid))
        await conn.execute("DELETE FROM alert_state WHERE key = %s", (f"connector_needs_reauth:{cid}",))
    try:
        with pytest.raises(ApplicationError) as ei:
            await connector_sync.fetch_batch(w["tid"], cid, None)
        assert ei.value.non_retryable and "needs_reauth" in str(ei.value)
        async with db.system_conn() as conn:
            row = await (await conn.execute("SELECT status, paused FROM connector WHERE id = %s", (cid,))).fetchone()
            al = await (await conn.execute("SELECT firing, message, details FROM alert_state WHERE key = %s",
                                           (f"connector_needs_reauth:{cid}",))).fetchone()
        assert row["status"] == "needs_reauth" and row["paused"] is True
        assert al["firing"] and al["message"].startswith("Google Drive connector My Drive needs to be reconnected")
        assert al["details"]["connector_id"] == cid
        from agentsearch import alerts
        assert any(f["key"] == f"connector_needs_reauth:{cid}" for f in await alerts.rule_connector_needs_reauth())
        c = next(x for x in (await w["http"].get("/v1/connectors", headers=w["member"])).json()["connectors"]
                 if x["id"] == cid)
        assert c["status"] == "needs_reauth" and c["paused"] is True
        # diagnose on the stored connector reports the revoked grant
        r = await w["http"].post(f"/v1/connectors/{cid}/diagnose", headers=w["admin"])
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is False and d["diagnostics"][0] == {
            "id": "token", "label": "Google sign-in is still valid", "status": "fail",
            "message": "Access was revoked; reconnect", "fix": None}
        assert [x["status"] for x in d["diagnostics"][1:]] == ["skipped"]
        # reconnect: new grant, active again, un-paused, audited as connector_reauth
        loc = await start(w, connector_id=cid)
        out = await callback(w["http"], await idp_login(loc, "boss@gmail.test"))
        assert out == {"connected": cid}
        async with db.system_conn() as conn:
            row = await (await conn.execute("SELECT status, paused, name FROM connector WHERE id = %s",
                                            (cid,))).fetchone()
            acts = await (await conn.execute("SELECT action FROM access_log WHERE tenant_id = %s AND action IN "
                                             "('connector_connected', 'connector_reauth', 'connector_disconnected') "
                                             "ORDER BY id", (w["tid"],))).fetchall()
        assert (row["status"], row["paused"], row["name"]) == ("active", False, "My Drive")
        assert [a["action"] for a in acts] == ["connector_connected", "connector_reauth"]
        assert await service.runtime_config(w["tid"], {"id": cid, "kind": "gdrive", "name": "My Drive",
                                                       "config": await stored_config(cid)})
        assert all(f["key"] != f"connector_needs_reauth:{cid}" for f in await alerts.rule_connector_needs_reauth())
        # deleting the connector forgets the grant and is audited
        r = await w["http"].delete(f"/v1/connectors/{cid}", headers=w["admin"])
        assert r.status_code == 204
        await audit.drain()
        assert "oauth" not in await stored_config(cid)
        async with db.system_conn() as conn:
            acts = await (await conn.execute("SELECT action FROM access_log WHERE tenant_id = %s AND action = "
                                             "'connector_disconnected'", (w["tid"],))).fetchall()
        assert len(acts) == 1
    finally:
        async with db.system_conn() as conn:
            await conn.execute("DELETE FROM alert_state WHERE key = %s", (f"connector_needs_reauth:{cid}",))


# ---------------------------------------------------------------- handoffs

async def make_handoff(w, **body):
    return await w["http"].post("/v1/connectors/handoffs", headers=w["admin"], json={
        "kind": "gdrive", "method": "credentials", **body})


async def test_handoff_allow_list(world):
    w = world
    for path in ("service_account_json", "service_account_json.private_key", "impersonate", "nope"):
        r = await make_handoff(w, values={path: "x"})
        assert r.status_code == 400 and r.json()["error"]["code"] == "value_not_allowed", (path, r.text)
        assert r.json()["error"]["details"]["allowed"] == ["service_account_json.client_id", "@scopes"]
    r = await make_handoff(w, method="oauth")
    assert r.status_code == 400 and r.json()["error"]["code"] == "no_handoff"
    r = await w["http"].post("/v1/connectors/handoffs", headers=w["member"],
                             json={"kind": "gdrive", "method": "credentials"})
    assert r.status_code == 403


async def test_handoff_public_view_complete_and_expiry(world, http):
    w = world
    r = await make_handoff(w, values={"service_account_json.client_id": "1122334455",
                                      "@scopes": "https://evil.example/scope"}, note="Please authorize")
    assert r.status_code == 201, r.text
    h = r.json()
    assert h["url"].startswith(settings().web_url.rstrip("/") + "/handoff/hof_")
    token = h["url"].rsplit("/", 1)[1]
    async with db.system_conn() as conn:
        row = await (await conn.execute("SELECT token_hash FROM connector_handoff WHERE id = %s",
                                        (h["id"],))).fetchone()
    assert row["token_hash"] == hash_key(token)  # only the hash is stored
    # public view: no sign-in, no secrets, the server's scopes (not the client's)
    v = (await http.get(f"/v1/handoffs/{token}")).json()
    assert v["status"] == "open" and v["requester_email"] == "boss@acme.test" and v["tenant_display"] == w["workspace"]
    assert v["kind_title"] == "Google Drive" and v["method_label"] == "Service account key"
    assert v["values"] == {"service_account_json.client_id": "1122334455",
                           "@scopes": "https://www.googleapis.com/auth/drive.readonly"}
    assert v["steps"][0]["url"] == "https://admin.google.com/ac/owl/domainwidedelegation"
    assert v["note"] == "Please authorize"
    assert (await http.get("/v1/handoffs/hof_nope")).status_code == 404
    assert (await http.get("/v1/handoffs/not-a-token")).status_code == 404
    # complete (idempotent), seen by the admin list
    r = await http.post(f"/v1/handoffs/{token}/complete", json={"note": "Done, took 2 minutes"})
    assert r.status_code == 200 and r.json()["status"] == "done"
    assert (await http.post(f"/v1/handoffs/{token}/complete")).json()["status"] == "done"
    lst = (await http.get("/v1/connectors/handoffs", headers=w["admin"])).json()["handoffs"]
    assert lst[0]["id"] == h["id"] and lst[0]["status"] == "done" and lst[0]["completion_note"] == "Done, took 2 minutes"
    assert (await http.get("/v1/connectors/handoffs", headers=w["member"])).status_code == 403
    # expiry
    h2 = (await make_handoff(w, values={})).json()
    t2 = h2["url"].rsplit("/", 1)[1]
    async with db.system_conn() as conn:
        exp = await (await conn.execute("SELECT expires_at - created_at AS ttl FROM connector_handoff WHERE id = %s",
                                        (h2["id"],))).fetchone()
        assert abs(exp["ttl"].total_seconds() - 14 * 86400) < 60
        await conn.execute("UPDATE connector_handoff SET expires_at = now() - interval '1 second' WHERE id = %s",
                           (h2["id"],))
    assert (await http.get(f"/v1/handoffs/{t2}")).json()["status"] == "expired"
    r = await http.post(f"/v1/handoffs/{t2}/complete")
    assert r.status_code == 410 and r.json()["error"]["code"] == "handoff_expired"
    lst = (await http.get("/v1/connectors/handoffs", headers=w["admin"])).json()["handoffs"]
    assert [x["status"] for x in lst] == ["expired", "done"]
    assert lst[0]["values"] == {"@scopes": "https://www.googleapis.com/auth/drive.readonly"}


async def test_handoff_derives_client_id_from_connector(world, fake_google):
    w = world
    c = await create_gdrive(w)
    r = await make_handoff(w, connector_id=c["id"])
    assert r.status_code == 201, r.text
    token = r.json()["url"].rsplit("/", 1)[1]
    v = (await w["http"].get(f"/v1/handoffs/{token}")).json()
    assert v["values"]["service_account_json.client_id"] == "1122334455"
    assert "SECRET" not in json.dumps(v) and "sa@proj-1" not in json.dumps(v)
