"""LLM gateway: Anthropic-Messages-compatible proxy with budget metering. Port: settings().gateway_port."""
import json
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from agentsearch import db, tracing
from agentsearch.config import settings
from agentsearch.llm import budget, pricing, routing
from agentsearch.llm.pricing import cost_usd
from agentsearch.llm.providers import CallContext, Provider, ProviderError, get_provider
from agentsearch.llm.tiers import TIERS

log = logging.getLogger("agentsearch.gateway")


class GatewayError(Exception):
    def __init__(self, status: int, etype: str, message: str):
        self.status, self.etype, self.message = status, etype, message


def err_body(etype: str, message: str) -> dict:
    return {"type": "error", "error": {"type": etype, "message": message}}


class ReserveIn(BaseModel):
    run_id: UUID
    tenant_id: UUID
    user_id: UUID
    tier: str


class SettleIn(BaseModel):
    outcome: str


class UsageMeter:
    """Accumulates usage from a message or from message_start + message_delta events."""

    def __init__(self, requested: str | None = None) -> None:
        self.model: str | None = None
        self.requested = requested  # priced by the requested model when the answering one is not configured
        self.usage: dict[str, int] = {}

    def merge(self, usage: dict | None) -> None:
        for k, v in (usage or {}).items():
            if isinstance(v, int) and not isinstance(v, bool):
                self.usage[k] = max(self.usage.get(k, 0), v)  # counts are cumulative

    def event(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "message_start":
            m = ev.get("message") or {}
            self.model = m.get("model") or self.model
            self.merge(m.get("usage"))
        elif t == "message_delta":
            self.merge(ev.get("usage"))

    @property
    def cost(self) -> Decimal:
        return cost_usd(self.model, self.usage, self.requested)

    @property
    def tokens(self) -> tuple[int, int]:
        u = self.usage
        return (sum(int(u.get(k, 0)) for k in ("input_tokens", "cache_read_input_tokens",
                                               "cache_creation_input_tokens")), int(u.get("output_tokens", 0)))


async def metered_sse(events: AsyncIterator, meter: "UsageMeter",
                      record: Callable[[], Awaitable[None]]) -> AsyncIterator[bytes]:
    """Re-emit upstream SSE and meter it. The usage is recorded even when the client goes away mid-stream (the
    worker aborts a stream whose tool JSON does not parse): Starlette cancels the response through an anyio cancel
    scope, which re-raises at every await inside it, so the cleanup runs in a shielded scope. Before this, the first
    shielded await raised and record() never ran: aborted attempts were not charged to the run's reservation."""
    try:
        async for name, data in events:
            meter.event(data)
            yield f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()
    finally:
        with anyio.CancelScope(shield=True):
            aclose = getattr(events, "aclose", None)
            try:
                if aclose:
                    await aclose()
            finally:
                await record()


def _check_token(x_api_key: str | None, authorization: str | None) -> None:
    supplied = x_api_key or ""
    if not supplied and authorization:
        scheme, _, tok = authorization.partition(" ")
        if scheme.lower() == "bearer":
            supplied = tok.strip()
    if not supplied or not secrets.compare_digest(supplied, settings().gateway_internal_token):
        raise GatewayError(401, "authentication_error", "invalid gateway credentials")


def create_app(provider: Provider | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        tracing.setup("agentsearch-llm-gateway")
        routing.reset()
        routing.routing().validate()  # fail closed: a bad config or a local_models_only breach refuses to start
        yield
        await db.close_pools()

    app = FastAPI(title="agentsearch-llm-gateway", lifespan=lifespan)
    app.add_middleware(tracing.ASGITracingMiddleware)

    cached: list[Provider] = []

    def prov() -> Provider:
        if provider is not None:
            return provider
        if not cached:
            cached.append(get_provider())  # one router (and one SDK client per endpoint) per process
        return cached[0]

    @app.exception_handler(GatewayError)
    async def _ge(_r: Request, e: GatewayError):
        return JSONResponse(err_body(e.etype, e.message), status_code=e.status)

    @app.exception_handler(HTTPException)
    async def _he(_r: Request, e: HTTPException):
        return JSONResponse(err_body("invalid_request_error", str(e.detail)), status_code=e.status_code)

    @app.exception_handler(RequestValidationError)
    async def _ve(_r: Request, e: RequestValidationError):
        return JSONResponse(err_body("invalid_request_error", str(e.errors())[:500]), status_code=400)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    async def require_token(x_api_key: str | None = Header(None), authorization: str | None = Header(None)):
        _check_token(x_api_key, authorization)

    deps = [Depends(require_token)]

    @app.post("/internal/reservations", dependencies=deps)
    async def reserve(body: ReserveIn):
        if body.tier not in TIERS:
            raise GatewayError(400, "invalid_request_error", f"unknown tier {body.tier}")
        try:
            return await budget.reserve(body.run_id, body.tenant_id, body.user_id, body.tier)
        except budget.BudgetExhausted as e:
            raise GatewayError(402, "budget_exhausted", str(e)) from e

    @app.get("/internal/reservations/{rid}", dependencies=deps)
    async def get_res(rid: UUID):
        try:
            return await budget.get(rid)
        except budget.ReservationNotFound as e:
            raise GatewayError(404, "not_found_error", "reservation not found") from e

    @app.post("/internal/reservations/{rid}/settle", dependencies=deps)
    async def settle(rid: UUID, body: SettleIn):
        if body.outcome not in ("success", "failure"):
            raise GatewayError(400, "invalid_request_error", "outcome must be success|failure")
        try:
            return await budget.settle(rid, body.outcome)
        except budget.ReservationNotFound as e:
            raise GatewayError(404, "not_found_error", "reservation not found") from e

    @app.post("/v1/messages", dependencies=deps)
    async def messages(request: Request,
                       x_as_reservation: str | None = Header(None),
                       anthropic_beta: str | None = Header(None)):
        if not x_as_reservation:
            raise GatewayError(400, "invalid_request_error", "x-as-reservation header required")
        try:
            res = await budget.get(UUID(x_as_reservation))
        except (ValueError, budget.ReservationNotFound) as e:
            raise GatewayError(404, "not_found_error", "reservation not found") from e
        if res["status"] != "open":
            raise GatewayError(409, "invalid_request_error", f"reservation is {res['status']}")
        if Decimal(str(res["spent_usd"])) >= Decimal(str(res["amount_usd"])):
            raise GatewayError(402, "budget_exhausted", "reservation budget exhausted")
        try:
            body: dict[str, Any] = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            raise GatewayError(400, "invalid_request_error", "body must be a JSON object") from None
        body.setdefault("model", settings().model)
        try:
            spec, _endpoint = routing.admit(body)
        except routing.RoutingError as e:
            raise GatewayError(e.status, e.etype, str(e)) from e
        tenant_id, rid = res["tenant_id"], res["reservation_id"]
        if spec.priced:
            remaining = Decimal(str(res["amount_usd"])) - Decimal(str(res["spent_usd"]))
            cap = pricing.affordable_max_tokens(body.get("model"), remaining, body)
        else:  # unpriced: the tier's run token cap bounds the run instead of dollars
            tier = TIERS.get(res["tier"])
            left = (tier.max_run_tokens if tier else 0) - await budget.tokens_spent(rid, tenant_id)
            cap = min(spec.max_output_tokens, left - len(json.dumps(body, separators=(",", ":"))) // 4)
        if cap < pricing.MIN_AFFORDABLE_OUTPUT:
            raise GatewayError(402, "budget_exhausted", "remaining reservation cannot pay for this call")
        body["max_tokens"] = min(int(body.get("max_tokens") or cap), cap)
        ctx = CallContext(tier=res["tier"], beta_header=anthropic_beta)
        meter = UsageMeter(body.get("model"))

        async def record() -> None:
            cost = meter.cost
            tin, tout = meter.tokens
            if cost > 0 or tin + tout > 0:
                await budget.add_spend(rid, tenant_id, cost, meter.model or meter.requested, tin, tout)

        if body.get("stream"):
            try:
                events = await prov().stream(body, ctx)
            except ProviderError as e:
                return JSONResponse(e.body, status_code=e.status)

            return StreamingResponse(metered_sse(events, meter, record), media_type="text/event-stream",
                                     headers={"cache-control": "no-cache"})
        try:
            msg = await prov().create(body, ctx)
        except ProviderError as e:
            return JSONResponse(e.body, status_code=e.status)
        meter.model = msg.get("model")
        meter.merge(msg.get("usage"))
        await record()
        return JSONResponse(msg)

    return app


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run("agentsearch.llm.gateway:app", host=settings().api_host, port=settings().gateway_port)


if __name__ == "__main__":
    main()
