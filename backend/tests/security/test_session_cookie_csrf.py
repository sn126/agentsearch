"""Browser session cookie: flags, CSRF (token + Origin), API-key exchange, legacy localStorage token
migration, sign-out, and that bearer clients are unaffected."""
import pytest
from support import take_session_cookie

from agentsearch import auth, db
from agentsearch.config import settings

from .conftest import bearer

pytestmark = pytest.mark.integration
NAME = settings().session_cookie_name


def cookie_attrs(resp) -> dict:
    h = next(h for h in resp.headers.get_list("set-cookie") if h.startswith(NAME + "="))
    parts = [p.strip() for p in h.split(";")]
    return {p.split("=", 1)[0].lower(): (p.split("=", 1)[1] if "=" in p else True) for p in parts[1:]}


async def sign_in(http, key, **headers):
    r = await http.post("/v1/auth/session", json={"api_key": key}, headers=headers)
    return r


def jar(token):
    return {"cookie": f"{NAME}={token}"}


async def test_key_exchange_sets_httponly_samesite_cookie(roles, monkeypatch):
    http = roles["http"]
    r = await sign_in(http, roles["keys"]["member"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["signed_in"] and body["via"] == "key" and len(body["csrf_token"]) == 64
    assert roles["keys"]["member"] not in r.text  # the key is never echoed
    a = cookie_attrs(r)
    assert a["httponly"] is True and a["samesite"].lower() == "lax" and a["path"] == "/"
    assert "secure" not in a  # http deployment; https adds Secure (next test)
    assert r.headers["cache-control"] == "no-store"
    token = take_session_cookie(r, http)
    assert token.startswith("ass_")
    monkeypatch.setattr(settings(), "session_cookie_secure", True)
    assert cookie_attrs(await sign_in(http, roles["keys"]["member"]))["secure"] is True


async def test_bad_key_and_cross_origin_sign_in_refused(roles):
    http = roles["http"]
    assert (await sign_in(http, "ask_nope")).status_code == 401
    r = await sign_in(http, roles["keys"]["member"], origin="https://evil.test")
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf_failed"


async def test_cookie_requests_need_csrf_token_and_allowed_origin(roles):
    http = roles["http"]
    r = await sign_in(http, roles["keys"]["admin"])
    token, csrf = take_session_cookie(r, http), r.json()["csrf_token"]
    # safe methods: the cookie alone is enough
    assert (await http.get("/v1/me", headers=jar(token))).status_code == 200
    s = (await http.get("/v1/auth/session", headers=jar(token))).json()
    assert s["csrf_token"] == csrf and s["signed_in"]
    # unsafe without / with a wrong token
    for h in ({}, {"x-csrf-token": "0" * 64}, {"x-csrf-token": auth.csrf_token("ass_other")}):
        r = await http.post("/v1/keys", headers={**jar(token), **h}, json={})
        assert r.status_code == 403 and r.json()["error"]["code"] == "csrf_failed", h
    # right token but a foreign Origin (or Referer)
    r = await http.post("/v1/keys", headers={**jar(token), "x-csrf-token": csrf, "origin": "https://evil.test"},
                        json={})
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf_failed"
    r = await http.post("/v1/keys", headers={**jar(token), "x-csrf-token": csrf, "origin": "",
                                             "referer": "https://evil.test/page"}, json={})
    assert r.status_code == 403
    # right token, allowed origin
    r = await http.post("/v1/keys", headers={**jar(token), "x-csrf-token": csrf}, json={"label": "via-cookie"})
    assert r.status_code == 201, r.text


async def test_cookie_and_csrf_under_a_path_prefix(roles, monkeypatch):
    """AS_PUBLIC_URL=https://sn126.com/agentsearch: the browser sends the cookie to the app's paths only, and the
    CSRF check works for prefixed requests. Uses the client's cookie jar, which honours Path like a browser."""
    base, http = "https://sn126.com/agentsearch", roles["http"]
    monkeypatch.setattr(settings(), "public_api_url", base)
    monkeypatch.setattr(settings(), "web_url", base)
    origin = {"origin": "https://sn126.com"}
    r = await http.post(f"{base}/v1/auth/session", json={"api_key": roles["keys"]["admin"]}, headers=origin)
    assert r.status_code == 200, r.text
    assert cookie_attrs(r)["path"] == "/agentsearch" and cookie_attrs(r)["secure"] is True
    csrf = r.json()["csrf_token"]
    assert (await http.get(f"{base}/v1/me")).status_code == 200
    assert "cookie" not in http.build_request("GET", "https://sn126.com/other").headers
    r = await http.post(f"{base}/v1/keys", json={}, headers=origin)
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf_failed"
    r = await http.post(f"{base}/v1/keys", json={}, headers={"origin": "https://evil.test", "x-csrf-token": csrf})
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf_failed"
    r = await http.post(f"{base}/v1/keys", json={}, headers={**origin, "x-csrf-token": csrf})
    assert r.status_code == 201, r.text
    r = await http.post(f"{base}/v1/auth/signout", headers={**origin, "x-csrf-token": csrf})
    assert r.status_code == 204 and cookie_attrs(r)["path"] == "/agentsearch"
    assert not http.cookies  # the clearing cookie has the same path, so the session cookie is gone


async def test_bearer_clients_need_no_csrf(roles):
    r = await roles["http"].post("/v1/keys", headers={**bearer(roles["keys"]["member"]), "origin": "https://x.test"},
                                 json={})
    assert r.status_code == 201


async def test_cookie_must_hold_a_session_not_an_api_key(roles):
    r = await roles["http"].get("/v1/me", headers=jar(roles["keys"]["member"]))
    assert r.status_code == 401


async def test_revoking_the_key_ends_its_browser_sessions(roles):
    http, h = roles["http"], bearer(roles["keys"]["admin"])
    made = (await http.post("/v1/keys", headers=h, json={"label": "for-browser"})).json()
    token = take_session_cookie(await sign_in(http, made["api_key"]), http)
    assert (await http.get("/v1/me", headers=jar(token))).status_code == 200
    assert (await http.delete(f"/v1/keys/{made['id']}", headers=h)).status_code == 204
    assert (await http.get("/v1/me", headers=jar(token))).status_code == 401


async def test_legacy_session_token_is_exchanged_once_and_revoked(roles):
    """A browser that kept an `ass_` token in localStorage before #60 swaps it for a cookie session with the same
    expiry; the old token stops working (it may have been exposed to page scripts)."""
    http = roles["http"]
    old = take_session_cookie(await sign_in(http, roles["keys"]["member"]), http)  # stands in for an SSO token
    async with db.system_conn() as conn:
        exp = (await (await conn.execute("SELECT expires_at FROM api_key WHERE key_hash = %s",
                                         (auth.hash_key(old),))).fetchone())["expires_at"]
    r = await sign_in(http, old)
    assert r.status_code == 200
    new = take_session_cookie(r, http)
    assert new != old
    assert (await http.get("/v1/me", headers=bearer(old))).status_code == 401
    assert (await http.get("/v1/me", headers=jar(new))).status_code == 200
    async with db.system_conn() as conn:
        exp2 = (await (await conn.execute("SELECT expires_at FROM api_key WHERE key_hash = %s",
                                          (auth.hash_key(new),))).fetchone())["expires_at"]
    assert exp2 == exp
    assert (await sign_in(http, old)).status_code == 401  # only once


async def test_signout_revokes_and_clears_cookie(roles):
    http = roles["http"]
    r = await sign_in(http, roles["keys"]["member"])
    token, csrf = take_session_cookie(r, http), r.json()["csrf_token"]
    r = await http.post("/v1/auth/signout", headers={**jar(token), "x-csrf-token": csrf})
    assert r.status_code == 204
    a = cookie_attrs(r)
    assert a.get("max-age") == "0" or "expires" in a
    assert (await http.get("/v1/me", headers=jar(token))).status_code == 401


async def test_session_endpoint_needs_the_cookie(roles):
    r = await roles["http"].get("/v1/auth/session", headers=bearer(roles["keys"]["member"]))
    assert r.status_code == 401
