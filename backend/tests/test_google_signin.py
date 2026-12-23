"""Sign in with Google (google_signin): ID token checks, email -> workspace resolution, the callback and the pick
ticket, with Google, Valkey and the database stubbed: no network, no infra."""
import json
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from agentsearch import google_signin as g
from agentsearch import sso
from agentsearch.auth import hash_key

CID, NONCE = "google-client-1.apps.googleusercontent.com", "nonce-g"


def _key(kid):
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return k, jwt.algorithms.RSAAlgorithm.to_jwk(k.public_key(), as_dict=True) | {"kid": kid, "alg": "RS256"}


KEY, JWK = _key("g1")
EVIL, _ = _key("g1")


def mint(key=KEY, **over):
    now = int(time.time())
    claims = {"iss": "https://accounts.google.com", "aud": CID, "azp": CID, "sub": "1234", "exp": now + 300,
              "iat": now, "nonce": NONCE, "email": "Alex@Example.com", "email_verified": True} | over
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm="RS256",
                      headers={"kid": "g1"})


class FakeValkey:
    def __init__(self):
        self.d = {}

    async def set(self, k, v, ex=None):
        self.d[k] = v

    async def getdel(self, k):
        return self.d.pop(k, None)


class S:  # settings stub
    oauth_google_client_id = CID
    oauth_google_client_secret = "secret"
    public_api_url = "https://as.test"
    base_path = ""
    sso_state_ttl_s = 600


@pytest.fixture(autouse=True)
def env(monkeypatch):
    kv = FakeValkey()
    fetched = []

    async def fetch(uri):
        fetched.append(uri)
        now = time.monotonic()
        sso._jwks[uri] = (now + 3600, now, {"keys": [JWK]})
        return {"keys": [JWK]}

    sso._jwks.clear()
    monkeypatch.setattr(sso, "_fetch_jwks", fetch)
    monkeypatch.setattr(g, "settings", lambda: S)
    monkeypatch.setattr(sso, "settings", lambda: S)
    monkeypatch.setattr(g.runlog, "client", lambda: kv)
    sessions = []

    async def sign_in(row, claims):
        sessions.append((row, claims))
        return {"token": "ass_test", "session_id": uuid4(), "expires_at": None}

    monkeypatch.setattr(g, "sign_in", sign_in)
    yield {"kv": kv, "fetched": fetched, "sessions": sessions}
    sso._jwks.clear()
    g._transport = None


def row(ws, sso_required=False):
    return {"tenant_id": uuid4(), "workspace": ws, "user_id": uuid4(), "sso_required": sso_required}


# ---------------------------------------------------------------- ID token

async def test_valid_google_token_lowercases_email(env):
    c = await g.verify_id_token(mint(), client_id=CID, nonce=NONCE)
    assert c["email"] == "alex@example.com"
    assert env["fetched"] == [g.JWKS_URI]
    assert (await g.verify_id_token(mint(iss="accounts.google.com"), client_id=CID, nonce=NONCE))["sub"] == "1234"


@pytest.mark.parametrize("over,code", [
    ({"iss": "https://evil.test"}, "token_invalid"),
    ({"aud": "other-client", "azp": None}, "token_invalid"),
    ({"azp": "other-client"}, "token_invalid"),
    ({"nonce": "replayed"}, "token_invalid"),
    ({"exp": int(time.time()) - 3600}, "token_invalid"),
    ({"email_verified": False}, "email_unverified"),
    ({"email_verified": None}, "email_unverified"),
    ({"email": None}, "email_missing"),
])
async def test_bad_google_tokens(over, code):
    with pytest.raises(sso.SsoError) as e:
        await g.verify_id_token(mint(**over), client_id=CID, nonce=NONCE)
    assert e.value.code == code


async def test_forged_signature_is_rejected():
    with pytest.raises(sso.SsoError) as e:
        await g.verify_id_token(mint(key=EVIL), client_id=CID, nonce=NONCE)
    assert e.value.code == "token_invalid"


# ---------------------------------------------------------------- resolution

def test_resolve():
    with pytest.raises(sso.SsoError) as e:
        g.resolve("a@x.com", [])
    assert e.value.code == "no_workspace" and "No workspace for a@x.com" in e.value.message
    one = row("acme")
    assert g.resolve("a@x.com", [one]) == {"kind": "one", "row": one}
    assert g.resolve("a@x.com", [one, row("corp", sso_required=True)]) == {"kind": "one", "row": one}
    two = [one, row("beta")]
    assert g.resolve("a@x.com", two) == {"kind": "pick", "rows": two}
    with pytest.raises(sso.SsoError) as e:
        g.resolve("a@x.com", [row("corp", sso_required=True)])
    assert e.value.code == "sso_required"


# ---------------------------------------------------------------- start / callback / choose

async def test_start_builds_google_url_and_binds_browser(env):
    url, binding = await g.start("//evil.test/x")
    u = urlsplit(url)
    q = {k: v[0] for k, v in parse_qs(u.query).items()}
    assert f"{u.scheme}://{u.netloc}{u.path}" == g.AUTHORIZE_URL
    assert q["redirect_uri"] == "https://as.test/v1/auth/oidc/callback" and q["client_id"] == CID
    assert q["code_challenge_method"] == "S256" and "openid" in q["scope"].split() and q["nonce"]
    rec = json.loads(env["kv"].d[sso.STATE_PREFIX + hash_key(q["state"])])
    assert rec["flow"] == "google" and rec["return_to"] == "/chat" and rec["binding"] == g._sha(binding)


async def test_start_when_not_configured(monkeypatch):
    class Off(S):
        oauth_google_client_id = None
    monkeypatch.setattr(g, "settings", lambda: Off)
    with pytest.raises(sso.SsoError) as e:
        await g.start(None)
    assert e.value.code == "google_not_configured"


def _google(token_body, status=200, seen=None):
    def handler(req: httpx.Request):
        if seen is not None:
            seen.append(parse_qs(req.content.decode()))
        return httpx.Response(status, json=token_body)
    g._transport = httpx.MockTransport(handler)


async def _started(env):
    url, binding = await g.start("/research")
    q = parse_qs(urlsplit(url).query)
    raw = env["kv"].d.pop(sso.STATE_PREFIX + hash_key(q["state"][0]))
    rec = json.loads(raw)
    rec["nonce"] = NONCE  # the minted token carries the test nonce
    return rec, binding


async def test_callback_one_workspace_signs_in(env, monkeypatch):
    rec, binding = await _started(env)
    acme = row("acme")

    async def mem(email):
        assert email == "alex@example.com"
        return [acme]
    monkeypatch.setattr(g, "memberships", mem)
    seen = []
    _google({"id_token": mint(), "access_token": "x"}, seen=seen)
    out = await g.complete(rec, "code-1", None, binding)
    assert out["fragment"] == {"token": "ass_test", "return_to": "/research", "workspace": "acme"}
    assert seen[0]["code_verifier"] == [rec["code_verifier"]] and seen[0]["redirect_uri"][0].endswith("/oidc/callback")
    assert env["sessions"][0][0] is acme


async def test_callback_rejects_other_browser_and_idp_error(env):
    rec, binding = await _started(env)
    for b in (None, "someone-elses-cookie"):
        with pytest.raises(sso.SsoError) as e:
            await g.complete(rec, "code-1", None, b)
        assert e.value.code == "invalid_state"
    with pytest.raises(sso.SsoError) as e:
        await g.complete(rec, None, "access_denied", binding)
    assert e.value.code == "idp_error"


async def test_callback_no_workspace(env, monkeypatch):
    rec, binding = await _started(env)

    async def mem(email):
        return []
    monkeypatch.setattr(g, "memberships", mem)
    _google({"id_token": mint()})
    with pytest.raises(sso.SsoError) as e:
        await g.complete(rec, "code-1", None, binding)
    assert e.value.code == "no_workspace" and "alex@example.com" in e.value.message
    assert env["sessions"] == []


async def test_several_workspaces_pick_then_choose_once(env, monkeypatch):
    rec, binding = await _started(env)
    rows = [row("acme"), row("beta")]

    async def mem(email):
        return rows
    monkeypatch.setattr(g, "memberships", mem)
    _google({"id_token": mint()})
    f = (await g.complete(rec, "code-1", None, binding))["fragment"]
    assert f["workspaces"] == "acme,beta" and f["email"] == "alex@example.com" and "token" not in f
    assert env["sessions"] == []
    with pytest.raises(sso.SsoError) as e:
        await g.choose(f["pick"], "gamma")  # not offered: the ticket is spent anyway
    assert e.value.code == "workspace_not_found"
    f = (await g.complete(rec, "code-1", None, binding))["fragment"]
    out = await g.choose(f["pick"], "beta")
    assert out == {"token": "ass_test", "return_to": "/research", "workspace": "beta"}
    assert env["sessions"][0][0]["user_id"] == rows[1]["user_id"]
    with pytest.raises(sso.SsoError) as e:
        await g.choose(f["pick"], "beta")  # single use
    assert e.value.code == "invalid_state"


async def test_choose_rechecks_membership(env, monkeypatch):
    rec, binding = await _started(env)
    rows = [row("acme"), row("beta")]

    async def mem(email):
        return rows
    monkeypatch.setattr(g, "memberships", mem)
    _google({"id_token": mint()})
    f = (await g.complete(rec, "code-1", None, binding))["fragment"]
    rows.pop()  # removed from beta meanwhile
    with pytest.raises(sso.SsoError) as e:
        await g.choose(f["pick"], "beta")
    assert e.value.code == "no_workspace"


async def test_token_endpoint_refusal(env):
    rec, binding = await _started(env)
    _google({"error": "invalid_grant"}, status=400)
    with pytest.raises(sso.SsoError) as e:
        await g.complete(rec, "code-1", None, binding)
    assert e.value.code == "idp_error" and "invalid_grant" in e.value.message
