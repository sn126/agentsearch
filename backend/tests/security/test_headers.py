"""Security headers on API responses."""
import pytest

from agentsearch.config import settings

pytestmark = pytest.mark.integration


async def test_api_headers(http):
    for path in ("/healthz", "/v1/me", "/v1/nope"):  # success, 401 and 404 alike
        r = await http.get(path)
        h = r.headers
        assert h["x-content-type-options"] == "nosniff"
        assert h["x-frame-options"] == "DENY"
        assert h["referrer-policy"] == "no-referrer"
        csp = h["content-security-policy"]
        assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
        assert "camera=()" in h["permissions-policy"]
        assert "strict-transport-security" not in h  # http deployment


async def test_hsts_on_https(http, monkeypatch):
    monkeypatch.setattr(settings(), "hsts", True)
    r = await http.get("/healthz")
    assert r.headers["strict-transport-security"].startswith("max-age=63072000")


async def test_cors_preflight_keeps_headers_and_credentials(http):
    r = await http.options("/v1/keys", headers={"origin": "http://localhost:3000", "access-control-request-method":
                                                 "POST", "access-control-request-headers": "x-csrf-token,content-type"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert r.headers["access-control-allow-credentials"] == "true"
    assert "x-csrf-token" in r.headers["access-control-allow-headers"].lower()
    assert r.headers["x-frame-options"] == "DENY"
    r = await http.options("/v1/keys", headers={"origin": "https://evil.test", "access-control-request-method": "POST"})
    assert r.headers.get("access-control-allow-origin") != "https://evil.test"


async def test_docs_page_policy_is_scoped(http):
    r = await http.get("/docs")
    assert "cdn.jsdelivr.net" in r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
