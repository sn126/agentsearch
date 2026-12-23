"""Delivery: webhook via httpx, syslog over TCP/TLS (octet-counted) or UDP. Both injectable for tests."""
import asyncio
import contextlib
import re
import ssl
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .config import Sink


class DeliveryError(Exception):
    """A delivery failed. The message is short and carries no secrets (no URL query, no header values)."""


def _tls_context(sink: Sink) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if ca := sink.effective_ca_file():
        ctx.load_verify_locations(cafile=ca)
    return ctx


async def send_webhook(sink: Sink, body: bytes, *, timeout_s: float = 10.0,
                       transport: httpx.AsyncBaseTransport | None = None) -> None:
    """POST the JSON batch; any 2xx is success, everything else raises DeliveryError."""
    try:
        headers = {"Content-Type": "application/json", **sink.headers()}
        async with httpx.AsyncClient(transport=transport, timeout=timeout_s, verify=_tls_context(sink)) as c:
            r = await c.post(sink.url, content=body, headers=headers)
    except Exception as e:
        raise DeliveryError(f"webhook error: {type(e).__name__}") from None
    if not 200 <= r.status_code < 300:
        raise DeliveryError(f"webhook status {r.status_code}")


ConnectFactory = Callable[[Sink, float], Awaitable[tuple[Any, Any]]]  # -> (reader, writer)


async def _connect(sink: Sink, timeout_s: float) -> tuple[Any, Any]:
    ctx = _tls_context(sink) if sink.transport == "tls" else None
    return await asyncio.wait_for(asyncio.open_connection(sink.host, sink.port, ssl=ctx), timeout_s)


async def send_syslog(sink: Sink, frames: list[bytes], *, timeout_s: float = 10.0,
                      connect: ConnectFactory | None = None) -> None:
    """TCP/TLS: all frames on one connection, drained before success. UDP: fire and forget (lossy)."""
    if sink.transport == "udp":
        await _send_udp(sink, frames)
        return
    try:
        _, writer = await (connect or _connect)(sink, timeout_s)
        try:
            for f in frames:
                writer.write(f)
            await asyncio.wait_for(writer.drain(), timeout_s)
        finally:
            writer.close()
            with contextlib.suppress(Exception):  # a close error does not undo a drained write
                await asyncio.wait_for(writer.wait_closed(), timeout_s)
    except Exception as e:
        raise DeliveryError(f"syslog error: {type(e).__name__}") from None


async def _send_udp(sink: Sink, frames: list[bytes]) -> None:
    """UDP carries one message per datagram without the octet-count prefix. Not at-least-once: loss is silent."""
    loop = asyncio.get_running_loop()
    try:
        tr, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, remote_addr=(sink.host, sink.port))
    except Exception as e:
        raise DeliveryError(f"syslog error: {type(e).__name__}") from None
    try:
        for f in frames:
            tr.sendto(f.split(b" ", 1)[1])
    finally:
        tr.close()


# ---- Microsoft Sentinel ----------------------------------------------------------------------------------------

_TOKENS: dict[tuple[str, str, str], tuple[str, float]] = {}  # (authority, tenant, client) -> (token, valid-until)
TOKEN_SKEW_S = 120.0


def clear_token_cache() -> None:
    _TOKENS.clear()


async def _sentinel_token(c: httpx.AsyncClient, sink: Sink) -> str:
    key = (sink.authority(), sink.tenant_id or "", sink.client_id or "")
    hit = _TOKENS.get(key)
    if hit and hit[1] > time.monotonic():
        return hit[0]
    r = await c.post(f"{key[0]}/{key[1]}/oauth2/v2.0/token", data={
        "grant_type": "client_credentials", "client_id": sink.client_id, "client_secret": sink.client_secret(),
        "scope": "https://monitor.azure.com/.default"})
    if r.status_code != 200:
        raise DeliveryError(f"sentinel token status {r.status_code}")
    body = r.json()
    _TOKENS[key] = (body["access_token"], time.monotonic() + float(body.get("expires_in", 3600)) - TOKEN_SKEW_S)
    return body["access_token"]


async def send_sentinel(sink: Sink, bodies: list[bytes], *, timeout_s: float = 10.0,
                        transport: httpx.AsyncBaseTransport | None = None) -> None:
    """POST each JSON-array body to the DCR stream. 200/204 = success; anything else raises DeliveryError (a 429's
    Retry-After is recorded in the message, never slept on). Bodies already accepted are redelivered next run."""
    url = (f"{sink.dce_endpoint.rstrip('/')}/dataCollectionRules/{sink.dcr_immutable_id}/streams/"
           f"{sink.stream_name}?api-version=2023-01-01")
    try:
        async with httpx.AsyncClient(transport=transport, timeout=timeout_s, verify=_tls_context(sink)) as c:
            for body in bodies:
                token = await _sentinel_token(c, sink)
                r = await c.post(url, content=body, headers={"Authorization": f"Bearer {token}",
                                                             "Content-Type": "application/json"})
                if r.status_code == 401:
                    _TOKENS.clear()
                if r.status_code not in (200, 204):
                    ra = re.sub(r"[^0-9]", "", r.headers.get("Retry-After", ""))[:6]
                    raise DeliveryError(f"sentinel status {r.status_code}" + (f" retry-after {ra}s" if ra else ""))
    except DeliveryError:
        raise
    except Exception as e:
        raise DeliveryError(f"sentinel error: {type(e).__name__}") from None
