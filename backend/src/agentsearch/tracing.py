"""Optional OpenTelemetry tracing over OTLP. Off by default.

Tracing turns on only when an OTLP endpoint is configured: `AS_OTEL_EXPORTER_OTLP_ENDPOINT` (settings
`otel_exporter_otlp_endpoint`) or the standard `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`.
`OTEL_SDK_DISABLED=true` always wins. Spans are exported over OTLP http/protobuf with a BatchSpanProcessor; the
exporter reads the other standard `OTEL_EXPORTER_OTLP_*` variables (headers, timeout, ...) itself.

Interface (also used by connector-sync code):
- `setup(service_name)`: idempotent; a no-op unless an endpoint is configured.
- `span(name, kind="internal", **attributes)`: a context manager (plain `with`, sync or async code) yielding an
  object with `.set_attribute(k, v)` and `.record_exception(e)`. A cheap no-op when tracing is off or the
  opentelemetry packages are missing (images built before they were added): it never raises.

Task handlers (agentsearch/tasks) wrap every task in a `RunTask:<kind>` span and every activity call in a
`RunActivity:<name>` span. Attribute names follow the OTel semantic conventions (HTTP, GenAI).
"""
from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

log = logging.getLogger(__name__)

_lock = threading.Lock()
_tracer: Any = None  # opentelemetry Tracer when enabled
_provider: Any = None
_service: str | None = None
_global_set = False


class _NoopSpan:
    __slots__ = ()

    def set_attribute(self, key: str, value: Any) -> None:
        pass

    def set_attributes(self, attributes: dict[str, Any]) -> None:
        pass

    def record_exception(self, exc: BaseException) -> None:
        pass

    def set_error(self, description: str | None = None) -> None:
        pass

    @property
    def is_recording(self) -> bool:
        return False


NOOP_SPAN = _NoopSpan()


def _value(v: Any) -> Any:
    """OTel attribute values are str/bool/int/float or homogeneous sequences of those."""
    if isinstance(v, (str, bool, int, float)):
        return v
    if isinstance(v, (list, tuple)):
        items = [x for x in v if x is not None]
        if all(isinstance(x, (str, bool, int, float)) for x in items) and len({type(x) for x in items}) <= 1:
            return list(items)
        return [str(x) for x in items]
    return str(v)


class _Span:
    __slots__ = ("_s",)

    def __init__(self, s: Any):
        self._s = s

    def set_attribute(self, key: str, value: Any) -> None:
        if value is None:
            return
        try:
            self._s.set_attribute(key, _value(value))
        except Exception:
            pass

    def set_attributes(self, attributes: dict[str, Any]) -> None:
        for k, v in attributes.items():
            self.set_attribute(k, v)

    def record_exception(self, exc: BaseException) -> None:
        try:
            from opentelemetry.trace import Status, StatusCode
            self._s.record_exception(exc)
            self._s.set_status(Status(StatusCode.ERROR, f"{type(exc).__name__}"))
        except Exception:
            pass

    def set_error(self, description: str | None = None) -> None:
        try:
            from opentelemetry.trace import Status, StatusCode
            self._s.set_status(Status(StatusCode.ERROR, description))
        except Exception:
            pass

    @property
    def is_recording(self) -> bool:
        return True


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def endpoint() -> str | None:
    """The configured OTLP endpoint, or None when tracing is off."""
    if _truthy(os.environ.get("OTEL_SDK_DISABLED")):
        return None
    try:
        from agentsearch.config import settings
        ep = settings().otel_exporter_otlp_endpoint
    except Exception:
        ep = None
    return (ep or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
            or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or None)


def _traces_url(ep: str) -> str:
    """The http/protobuf exporter wants the full traces URL; the generic endpoint is a base URL (OTel spec)."""
    if os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") == ep or ep.rstrip("/").endswith("/v1/traces"):
        return ep
    return ep.rstrip("/") + "/v1/traces"


def enabled() -> bool:
    return _tracer is not None


def setup(service_name: str, *, exporter: Any = None) -> None:
    """Start tracing for this process if an OTLP endpoint is configured. Idempotent; never raises.
    `exporter` (tests): export to this SpanExporter synchronously, whatever the configuration."""
    global _tracer, _provider, _service, _global_set
    with _lock:
        if _tracer is not None and exporter is None:
            return
        ep = None if exporter is not None else endpoint()
        if exporter is None and not ep:
            return
        try:
            from opentelemetry import trace
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
        except ImportError as e:
            log.warning("tracing requested but opentelemetry packages are missing (%s): tracing stays off", e)
            return
        try:
            attrs = {"service.name": os.environ.get("OTEL_SERVICE_NAME") or service_name}
            provider = TracerProvider(resource=Resource.create(attrs))
            if exporter is not None:
                provider.add_span_processor(SimpleSpanProcessor(exporter))
            else:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=_traces_url(ep))))
            if not _global_set:  # the global provider can be set once per process; instrumentations use it
                trace.set_tracer_provider(provider)
                _global_set = True
            if _provider is not None and _provider is not provider:
                try:
                    _provider.shutdown()
                except Exception:
                    pass
            _provider, _service = provider, attrs["service.name"]
            _tracer = provider.get_tracer("agentsearch")
            if exporter is None:
                log.info("tracing on: service %s, OTLP %s", _service, _traces_url(ep))
        except Exception as e:
            log.warning("tracing setup failed, tracing stays off: %s", e)
            _tracer = None


def shutdown() -> None:
    """Flush and stop (tests, process exit). Tracing is off afterwards."""
    global _tracer, _provider
    with _lock:
        p, _tracer, _provider = _provider, None, None
    if p is not None:
        try:
            p.shutdown()
        except Exception:
            pass


def tracer() -> Any:
    """The OTel Tracer when tracing is on, else None (for instrumentations that take a tracer)."""
    return _tracer


_KINDS = ("internal", "server", "client", "producer", "consumer")


@contextmanager
def span(name: str, kind: str = "internal", **attributes: Any) -> Iterator[Any]:
    t = _tracer
    if t is None:
        yield NOOP_SPAN
        return
    try:
        from opentelemetry.trace import SpanKind
        sk = getattr(SpanKind, (kind if kind in _KINDS else "internal").upper())
        cm = t.start_as_current_span(name, kind=sk, record_exception=False, set_status_on_exception=False,
                                     attributes={k: _value(v) for k, v in attributes.items() if v is not None})
        s = cm.__enter__()
    except Exception:
        yield NOOP_SPAN
        return
    wrapped = _Span(s)
    try:
        yield wrapped
    except BaseException as e:
        if not isinstance(e, GeneratorExit):
            wrapped.record_exception(e)
        try:
            cm.__exit__(type(e), e, e.__traceback__)
        except Exception:
            pass
        raise
    else:
        try:
            cm.__exit__(None, None, None)
        except Exception:
            pass


# ---------------------------------------------------------------- HTTP server spans (ASGI)


class ASGITracingMiddleware:
    """One SERVER span per HTTP request, HTTP semconv attribute names; W3C trace context is read from the
    request headers. A pass-through when tracing is off (checked per request, so setup() may run later)."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or _tracer is None:
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET")
        token = None
        try:
            from opentelemetry import context, propagate
            carrier = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers") or []}
            token = context.attach(propagate.extract(carrier))
        except Exception:
            token = None
        status = {"code": None}

        async def send_wrapper(message: dict) -> None:
            if message.get("type") == "http.response.start":
                status["code"] = message.get("status")
            await send(message)

        server = scope.get("server") or (None, None)
        try:
            with span(f"{method}", "server", **{
                "http.request.method": method, "url.path": scope.get("path"), "url.scheme": scope.get("scheme"),
                "server.address": server[0], "server.port": server[1],
                "network.protocol.version": scope.get("http_version"),
                "user_agent.original": _header(scope, b"user-agent"),
            }) as s:
                try:
                    await self.app(scope, receive, send_wrapper)
                finally:
                    route = getattr(scope.get("route"), "path", None)
                    if route:
                        s.set_attribute("http.route", route)
                        try:
                            s._s.update_name(f"{method} {route}")  # type: ignore[attr-defined]
                        except Exception:
                            pass
                    if status["code"] is not None:
                        s.set_attribute("http.response.status_code", status["code"])
                        if status["code"] >= 500:
                            s.set_error(str(status["code"]))
        finally:
            if token is not None:
                try:
                    from opentelemetry import context
                    context.detach(token)
                except Exception:
                    pass


def _header(scope: dict, name: bytes) -> str | None:
    for k, v in scope.get("headers") or []:
        if k.lower() == name:
            return v.decode("latin-1")
    return None
