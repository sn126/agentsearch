"""FastAPI app. Routers are owned per area."""
import importlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from agentsearch import audit, db, metrics, tracing
from agentsearch import index as chunk_index
from agentsearch.api import models as m
from agentsearch.api.base_path import BasePathMiddleware
from agentsearch.api.security_headers import SecurityHeadersMiddleware
from agentsearch.auth import require_principal
from agentsearch.authz import public
from agentsearch.config import settings
from agentsearch.db import rls_check
from agentsearch.types import Principal

EE_ROUTERS = ["scim"]
ROUTER_MODULES = ["search", "research", "chat", "runs", "monitors", "connectors", "budget", "admin",
                  "signup", "operator", "tenant", "tenant_audit", "service_accounts", "keys", "sso", "documents", "onboarding",
                  "connect", "suggest", "directory", "lifecycle", "access", "admin_console"]
VERSION = "0.1.0"
LLMS_TXT = Path(__file__).with_name("llms.txt")
log = logging.getLogger(__name__)

DESCRIPTION = """Multi-tenant search and answer API. Authenticate with `Authorization: Bearer <api key>`
(use **Authorize** above). Every error is `{"error": {"code", "message", "details"?}}`.
Agent-friendly guide: [/llms.txt](%s/llms.txt)."""

STATUS_CODES = {401: "unauthenticated", 403: "forbidden", 404: "not_found", 405: "method_not_allowed",
                409: "conflict", 422: "invalid_request", 429: "rate_limited"}


def llms_text() -> str:
    """llms.txt; under a path prefix it states the base URL that its paths are relative to."""
    text, base = LLMS_TXT.read_text(), settings().public_api_url.rstrip("/")
    if not settings().base_path:
        return text
    title, rest = text.split("\n", 1)
    note = f"\nBase URL: {base}\nEvery path in this guide (/v1/..., /docs, /openapi.json) is relative to it.\n"
    return title + "\n" + note + rest.replace("localhost:8180", base)


def envelope(status: int, code: str, message: str, details=None, headers=None) -> JSONResponse:
    body: dict = {"code": code, "message": message}
    if details is not None:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status, headers=headers)


@asynccontextmanager
async def lifespan(app: FastAPI):
    tracing.setup("agentsearch-api")  # no-op unless an OTLP endpoint is configured
    await rls_check.check()  # refuse to serve with a broken RLS setup (db/rls_check.py)
    try:  # feature-detect the chunk index (pg_textsearch BM25 or tsvector) and report it once
        logging.getLogger("agentsearch.api").info("chunk index: %s", await chunk_index.describe())
    except Exception:  # search reports the error itself; startup must not depend on it)
        logging.getLogger("agentsearch.api").exception("chunk index probe failed")
    yield
    await audit.drain()
    await db.close_pools()


def create_app() -> FastAPI:
    app = FastAPI(title="agentsearch", version=VERSION, description=DESCRIPTION % settings().base_path,
                  lifespan=lifespan, openapi_tags=[{"name": "operator", "description": "Deployment operator API (operator token)."}])
    app.add_middleware(metrics.RequestCountMiddleware)
    app.add_middleware(audit.RequestIdMiddleware)
    app.add_middleware(tracing.ASGITracingMiddleware)  # outermost of ours: spans cover the whole request
    app.add_middleware(
        CORSMiddleware, allow_origins=settings().cors_origin_list(), allow_credentials=True,
        allow_methods=["*"], allow_headers=["*"], expose_headers=["X-Request-Id"],
    )
    app.add_middleware(SecurityHeadersMiddleware)  # also covers CORS preflights and error responses
    app.add_middleware(BasePathMiddleware)  # outermost: the others see the request with its root_path set

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_req: Request, exc: StarletteHTTPException):
        if isinstance(exc.detail, dict) and "code" in exc.detail:  # already shaped by the route
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        return envelope(exc.status_code, STATUS_CODES.get(exc.status_code, "error"), str(exc.detail), None,
                        exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_req: Request, exc: RequestValidationError):
        # Drop `input` and `ctx`: they echo the request body (possibly secrets) and may not be serialisable.
        details = [{k: v for k, v in e.items() if k in ("type", "loc", "msg")} for e in exc.errors()]
        return envelope(422, "invalid_request", "request validation failed", details)

    @app.exception_handler(Exception)
    async def unhandled(_req: Request, exc: Exception):
        log.exception("unhandled error", exc_info=exc)
        rid = audit.request_id_var.get()  # ServerErrorMiddleware sits outside ours, so add the header here
        return envelope(500, "internal_error", "internal server error", headers={"X-Request-Id": rid} if rid else None)

    @app.get("/v1", dependencies=[Depends(public("service metadata"))], response_model=m.ServiceInfo, tags=["meta"])
    async def service_info():
        base = settings().base_path
        return {"name": "agentsearch", "version": VERSION, "docs": f"{base}/docs", "llms": f"{base}/llms.txt"}

    @app.get("/llms.txt", dependencies=[Depends(public("service metadata"))], response_class=PlainTextResponse, tags=["meta"], summary="Agent-friendly API guide")
    async def llms_txt():
        return PlainTextResponse(llms_text(), media_type="text/plain; charset=utf-8")

    @app.get("/v1/me", response_model=m.MeOut, tags=["meta"], responses=m.errors(401))
    async def me(p: Principal = Depends(require_principal)):
        async with db.tenant_conn(p.tenant_id) as conn:
            row = await (await conn.execute(
                "SELECT t.name, k.label FROM tenant t LEFT JOIN api_key k ON k.id = %s AND k.tenant_id = t.id "
                "WHERE t.id = %s", (p.key_id, p.tenant_id))).fetchone()
        via = "key" if p.key_kind != "session" else ("google" if row and row["label"] == "google" else "sso")
        return {"tenant_id": p.tenant_id, "user_id": p.user_id, "email": p.email, "role": p.role, "kind": p.kind,
                "scopes": sorted(p.scopes), "principals": sorted(p.principals), "auth": p.key_kind,
                "session_expires_at": p.key_expires_at, "workspace": row["name"] if row else None,
                "signed_in_via": via}

    @app.get("/healthz", dependencies=[Depends(public("service metadata"))], response_model=m.Ok, tags=["meta"])
    async def healthz():
        return {"ok": True}

    for name in ROUTER_MODULES:
        try:
            mod = importlib.import_module(f"agentsearch.api.routers.{name}")
        except ModuleNotFoundError as e:
            if e.name == f"agentsearch.api.routers.{name}":
                continue
            raise
        app.include_router(mod.router)
    for name in EE_ROUTERS:  # commercial ee/ pack: mounted only when present
        try:
            mod = importlib.import_module(f"agentsearch.ee.{name}.router")
        except ModuleNotFoundError as e:
            if e.name in (f"agentsearch.ee.{name}.router", f"agentsearch.ee.{name}", "agentsearch.ee"):
                continue
            raise
        for r in mod.routers:
            app.include_router(r)

    def openapi():
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(title=app.title, version=app.version, description=app.description,
                             routes=app.routes, tags=app.openapi_tags)
        # Validation failures use the shared envelope, not FastAPI's HTTPValidationError.
        for item in schema["paths"].values():
            for op in item.values():
                r = (op.get("responses") or {}).get("422")
                if r:
                    r["description"] = "Invalid request"
                    r["content"] = {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}}
        for k in ("HTTPValidationError", "ValidationError"):
            schema.get("components", {}).get("schemas", {}).pop(k, None)
        app.openapi_schema = schema
        return schema

    app.openapi = openapi
    return app


app = create_app()
