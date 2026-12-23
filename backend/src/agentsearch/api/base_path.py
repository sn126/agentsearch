"""Serving under a path prefix: `https://host/agentsearch/v1/...` as well as `/v1/...`.

A reverse proxy that does not rewrite paths delivers the public path unchanged. When the public
API URL carries a path (`Settings.base_path`), requests under it get that path as their ASGI `root_path`: Starlette
then routes on the rest, and the docs page, the OpenAPI `servers` entry, slash redirects and `request.base_url` all
keep the prefix. Requests without the prefix (container health checks, internal calls) are routed as they are.
"""
from starlette._utils import get_route_path

from agentsearch.config import settings


def route_path(scope) -> str:
    """The request path without the public prefix: what middlewares compare with "/healthz", "/docs" etc."""
    return get_route_path(scope)


class BasePathMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        base = settings().base_path
        if base and scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            if path == base or path.startswith(base + "/"):
                scope = {**scope, "root_path": base}
        await self.app(scope, receive, send)
