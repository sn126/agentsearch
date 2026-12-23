"""Security headers on every API response. Pure ASGI, like the other middlewares here.

The API serves JSON, SSE, CSV and redirects, never HTML of its own, so its CSP denies everything; the bundled API
docs pages (/docs, /redoc: FastAPI's Swagger UI / ReDoc, loaded from jsDelivr with an inline bootstrap script) get
a policy that allows exactly that. HSTS is sent when the public API URL is https (AS_HSTS overrides); under a path
prefix it leaves out includeSubDomains, because the host and its subdomains belong to someone else's site.
"""
from agentsearch.api.base_path import route_path
from agentsearch.config import settings

API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
DOCS_CSP = ("default-src 'none'; script-src 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' data: https://fastapi.tiangolo.com "
            "https://cdn.redoc.ly; connect-src 'self'; worker-src blob:; frame-ancestors 'none'; base-uri 'none'")
DOCS_PATHS = ("/docs", "/redoc")
HSTS = "max-age=63072000; includeSubDomains"
HSTS_SHARED_HOST = "max-age=63072000"


def headers_for(path: str) -> list[tuple[bytes, bytes]]:
    out = [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
           (b"referrer-policy", b"no-referrer"),
           (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
           (b"cross-origin-opener-policy", b"same-origin"),
           (b"content-security-policy", (DOCS_CSP if path.startswith(DOCS_PATHS) else API_CSP).encode())]
    if settings().hsts_on():
        out.append((b"strict-transport-security", (HSTS_SHARED_HOST if settings().base_path else HSTS).encode()))
    return out


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        extra = headers_for(route_path(scope))
        names = {k for k, _ in extra}

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                kept = [(k, v) for k, v in message.get("headers", []) if k.lower() not in names]
                message = {**message, "headers": kept + extra}
            await send(message)

        await self.app(scope, receive, send_with_headers)
