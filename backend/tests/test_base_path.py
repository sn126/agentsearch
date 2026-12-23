"""Serving under a path prefix (AS_PUBLIC_URL with a path): the strip layer, cookie paths,
absolute and redirect URLs, return_to checks, and that a root deployment is unchanged. No infra."""
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import Response

from agentsearch import google_signin, metrics, oauth_broker, sso
from agentsearch.api.app import create_app
from agentsearch.api.routers import sso as sso_routes
from agentsearch.auth import allowed_origins
from agentsearch.config import Settings, settings

PREFIXED, ROOT = "https://sn126.com/agentsearch", "https://agentsearch.example.com"


def make(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def use(monkeypatch, public_url: str) -> None:
    s = make(public_url=public_url)
    for k in ("public_url", "public_api_url", "web_url"):
        monkeypatch.setattr(settings(), k, getattr(s, k))


def client(base="https://sn126.com") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url=base)


@pytest.fixture(autouse=True)
def _no_metrics(monkeypatch):
    monkeypatch.setattr(metrics, "_schedule", lambda is_5xx: None)


def test_base_path_is_derived_from_the_public_url():
    for url in (PREFIXED, PREFIXED + "/"):
        s = make(public_url=url)
        assert (s.base_path, s.cookie_path) == ("/agentsearch", "/agentsearch")
        assert s.public_api_url == s.web_url == PREFIXED
        assert s.cors_origin_list() == ["http://localhost:3000", "https://sn126.com"]  # origins have no path
    for s in (make(), make(public_url=ROOT), make(public_url=ROOT + "/")):
        assert (s.base_path, s.cookie_path) == ("", "/")
    assert make(cors_origins=PREFIXED + ", https://b.example/").cors_origin_list() == ["https://b.example",
                                                                                      "https://sn126.com"]


@pytest.mark.parametrize("path", ["/a;Domain=x", "/a b", "/..", "/a//b", "/a%2fb"])
def test_unsafe_prefixes_are_refused(path):
    with pytest.raises(ValueError, match="path of AS_PUBLIC_URL"):
        make(public_url="https://h.example" + path)


async def test_prefixed_and_plain_paths_reach_the_same_routes(monkeypatch):
    use(monkeypatch, PREFIXED)
    async with client() as c:
        for path in ("/agentsearch/v1", "/v1"):
            r = await c.get(path)
            assert r.status_code == 200, path
            assert r.json()["docs"] == "/agentsearch/docs" and r.json()["llms"] == "/agentsearch/llms.txt"
        for path in ("/agentsearch/healthz", "/healthz"):
            assert (await c.get(path)).json() == {"ok": True}
        assert (await c.get("/agentsearch/v1/me")).status_code == 401  # routed, then refused
        for path in ("/agentsearchx/healthz", "/agentsearch/agentsearch/healthz", "/other/healthz"):
            assert (await c.get(path)).status_code == 404, path


async def test_docs_openapi_and_llms_txt_carry_the_prefix(monkeypatch):
    use(monkeypatch, PREFIXED)
    async with client() as c:
        docs = await c.get("/agentsearch/docs")
        assert "'/agentsearch/openapi.json'" in docs.text and "cdn.jsdelivr.net" in docs.headers[
            "content-security-policy"]
        spec = (await c.get("/agentsearch/openapi.json")).json()
        assert spec["servers"] == [{"url": "/agentsearch"}] and "/v1/search" in spec["paths"]
        assert "(/agentsearch/llms.txt)" in spec["info"]["description"]
        text = (await c.get("/agentsearch/llms.txt")).text
        assert f"Base URL: {PREFIXED}\n" in text and f"curl -s {PREFIXED}/v1/search" in text
        assert "localhost:8180" not in text


async def test_root_deployment_is_unchanged(monkeypatch):
    use(monkeypatch, ROOT)
    async with client(ROOT) as c:
        assert (await c.get("/v1")).json()["docs"] == "/docs"
        assert (await c.get("/agentsearch/healthz")).status_code == 404
        r = await c.get("/healthz")
        assert r.headers["strict-transport-security"] == "max-age=63072000; includeSubDomains"
        assert "'/openapi.json'" in (await c.get("/docs")).text
        spec = (await c.get("/openapi.json")).json()
        assert "servers" not in spec and "[/llms.txt](/llms.txt)" in spec["info"]["description"]
        assert "Base URL:" not in (await c.get("/llms.txt")).text


async def test_hsts_leaves_the_host_owners_subdomains_alone(monkeypatch):
    use(monkeypatch, PREFIXED)
    async with client() as c:
        assert (await c.get("/healthz")).headers["strict-transport-security"] == "max-age=63072000"


async def test_health_checks_are_not_counted_under_the_prefix(monkeypatch):
    use(monkeypatch, PREFIXED)
    seen = []
    monkeypatch.setattr(metrics, "_schedule", seen.append)
    async with client() as c:
        await c.get("/agentsearch/healthz")
        assert seen == []
        await c.get("/agentsearch/v1")
        assert seen == [False]


@pytest.mark.parametrize("url,path", [(PREFIXED, "/agentsearch"), (ROOT, "/")])
def test_session_cookie_path(monkeypatch, url, path):
    use(monkeypatch, url)
    for act in (lambda r: sso_routes.set_session_cookie(r, "ass_x"), sso_routes.clear_session_cookie):
        r = Response()
        act(r)
        attrs = [p.strip() for p in r.headers["set-cookie"].split(";")]
        assert f"Path={path}" in attrs and "Secure" in attrs and "HttpOnly" in attrs


@pytest.mark.parametrize("url", [PREFIXED, ROOT])
async def test_redirect_uris_and_web_urls(monkeypatch, url):
    use(monkeypatch, url)
    assert sso.redirect_uri() == url + "/v1/auth/oidc/callback"
    assert oauth_broker.redirect_uri() == url + "/v1/connectors/oauth/callback"
    assert sso.web_callback_url({"ok": "1"}) == url + "/auth/callback#ok=1"
    assert oauth_broker.web_redirect(connected="c1") == url + "/connectors?connected=c1"
    assert sso.public_view(None, "acme")["sign_in_url"] == url + "/signin?workspace=acme"
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    assert origin in allowed_origins() and not any(urlsplit(o).path for o in allowed_origins())


@pytest.mark.parametrize("url,prefix", [(PREFIXED, "/agentsearch"), (ROOT, "")])
async def test_google_sign_in_round_trip_urls(monkeypatch, url, prefix):
    use(monkeypatch, url)
    monkeypatch.setattr(settings(), "oauth_google_client_id", "cid.apps.googleusercontent.com")
    monkeypatch.setattr(settings(), "oauth_google_client_secret", "s")

    class Valkey:
        async def set(self, *a, **kw): ...

    monkeypatch.setattr(google_signin.runlog, "client", Valkey)
    async with client("https://" + urlsplit(url).netloc) as c:
        r = await c.get(prefix + "/v1/auth/google/start")
        assert r.status_code == 302
        assert parse_qs(urlsplit(r.headers["location"]).query)["redirect_uri"] == [url + "/v1/auth/oidc/callback"]
        assert f"Path={prefix}/v1/auth/oidc/callback" in r.headers["set-cookie"]
        # a failed callback lands on the web app's page, under the prefix
        r = await c.get(prefix + "/v1/auth/oidc/callback")
        assert r.status_code == 302 and r.headers["location"].startswith(url + "/auth/callback#error=")


def test_return_to_under_a_prefix(monkeypatch):
    use(monkeypatch, PREFIXED)
    ok = {"/research?x=1": "/research?x=1", "/agentsearch/chat": "/chat", "/agentsearch": "/",
          "/agentsearch?x=1": "/?x=1", "/agentsearchx": "/agentsearchx", "/chat?next=../x": "/chat?next=../x"}
    for given, want in ok.items():
        assert sso.safe_return_to(given) == want, given
    for bad in ("//evil.test", "/agentsearch//evil.test", "https://evil.test", "/../other", "/agentsearch/../other",
                "/a/%2e%2e/%2E./other", "/x\\y", None):
        assert sso.safe_return_to(bad) == "/chat", bad
    use(monkeypatch, ROOT)
    assert sso.safe_return_to("/agentsearch/chat") == "/agentsearch/chat"
