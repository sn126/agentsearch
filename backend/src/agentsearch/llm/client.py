"""Caller-side helpers for the LLM gateway (used by the agent runtime)."""
from dataclasses import dataclass
from uuid import UUID

import anthropic
import httpx

from agentsearch.config import settings
from agentsearch.llm.budget import BudgetExhausted

# Tests may point the helpers at an in-process app: client._transport = httpx.ASGITransport(app=app)
_transport: httpx.AsyncBaseTransport | None = None


@dataclass(frozen=True)
class Reservation:
    id: str
    amount_usd: float


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings().llm_gateway_url, transport=_transport, timeout=30.0,
        headers={"x-api-key": settings().gateway_internal_token},
    )


async def reserve(run_id: UUID | str, tenant_id: UUID | str, user_id: UUID | str, tier: str) -> Reservation:
    async with _http() as c:
        r = await c.post("/internal/reservations", json={
            "run_id": str(run_id), "tenant_id": str(tenant_id), "user_id": str(user_id), "tier": tier})
    if r.status_code == 402:
        raise BudgetExhausted("", r.json().get("error", {}).get("message", "budget exhausted"))
    r.raise_for_status()
    j = r.json()
    return Reservation(j["reservation_id"], j["amount_usd"])


async def settle(reservation_id: str, outcome: str) -> dict:
    """outcome: 'success' | 'failure'. Idempotent."""
    async with _http() as c:
        r = await c.post(f"/internal/reservations/{reservation_id}/settle", json={"outcome": outcome})
    r.raise_for_status()
    return r.json()


async def get_reservation(reservation_id: str) -> dict:
    async with _http() as c:
        r = await c.get(f"/internal/reservations/{reservation_id}")
    r.raise_for_status()
    return r.json()


def anthropic_client(reservation_id: str, http_client=None) -> anthropic.AsyncAnthropic:
    kw = {"http_client": http_client} if http_client is not None else {}
    return anthropic.AsyncAnthropic(
        base_url=settings().llm_gateway_url, api_key=settings().gateway_internal_token,
        default_headers={"x-as-reservation": str(reservation_id)}, **kw,
    )
