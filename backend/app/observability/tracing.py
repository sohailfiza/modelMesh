"""OpenTelemetry tracing setup and helpers.

A tracer provider is always installed so log lines carry trace ids. Spans are exported only when
``OTEL_EXPORTER_OTLP_ENDPOINT`` is configured.

Privacy rule: spans never carry prompt or completion text, request or response bodies, headers or
credentials. Database spans hold the SQL text with bind placeholders (never the parameters),
Redis spans hold the command name with arguments replaced by ``?``, and HTTP client spans hold
the method, URL and status. Provider credentials travel in headers, which are not recorded.
"""

from __future__ import annotations

import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, Status, StatusCode, use_span

from app.core.settings import Settings

if TYPE_CHECKING:
    import httpx
    from fastapi import FastAPI
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncEngine

AttrValue = str | bool | int | float

__all__ = [
    "add_event",
    "end_attempt_span",
    "get_tracer",
    "install_tracer_provider",
    "instrument_engine",
    "instrument_http_client",
    "instrument_redis",
    "set_attributes",
    "setup_tracing",
    "span",
    "start_span",
    "use_span",
]

_provider: TracerProvider | None = None
_instrumented_engines: weakref.WeakSet[Any] = weakref.WeakSet()


def install_tracer_provider(
    settings: Settings, *, extra_processor: SpanProcessor | None = None
) -> TracerProvider:
    """Install the global tracer provider once per process (API and worker alike)."""
    global _provider
    if _provider is None:
        provider = TracerProvider(
            resource=Resource.create(
                {
                    "service.name": settings.otel_service_name,
                    "service.version": settings.version,
                    "deployment.environment": settings.env,
                }
            )
        )
        if settings.otel_exporter_otlp_endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            endpoint = settings.otel_exporter_otlp_endpoint.rstrip("/") + "/v1/traces"
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        trace.set_tracer_provider(provider)
        _provider = provider
    if extra_processor is not None:
        _provider.add_span_processor(extra_processor)
    return _provider


def setup_tracing(app: FastAPI, settings: Settings) -> None:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    install_tracer_provider(settings)
    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls="health,ready,metrics",
        # Never record request/response bodies or headers on spans.
        http_capture_headers_server_request=[],
        http_capture_headers_server_response=[],
    )


def instrument_engine(engine: AsyncEngine) -> None:
    """Database spans for one engine. ``SQLAlchemyInstrumentor`` is a process-wide singleton
    that only instruments the first engine it sees, so the engine tracer is attached directly."""
    from opentelemetry.instrumentation.sqlalchemy.engine import EngineTracer
    from opentelemetry.metrics import get_meter
    from opentelemetry.semconv._incubating.metrics.db_metrics import (
        create_db_client_connection_count,
    )

    sync_engine = engine.sync_engine
    if sync_engine in _instrumented_engines:
        return
    EngineTracer(  # type: ignore[no-untyped-call]
        trace.get_tracer("opentelemetry.instrumentation.sqlalchemy"),
        sync_engine,
        create_db_client_connection_count(get_meter("modelmesh.db")),
        enable_commenter=False,
    )
    _instrumented_engines.add(sync_engine)


def instrument_redis(client: Redis) -> None:
    """Redis command spans. Arguments are sanitized to ``?`` by the instrumentation."""
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    RedisInstrumentor.instrument_client(client)


def instrument_http_client(client: httpx.AsyncClient) -> None:
    """Outgoing HTTP spans for a provider client (method, URL, status; no headers or bodies)."""
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    HTTPXClientInstrumentor.instrument_client(client)


def get_tracer(name: str) -> trace.Tracer:
    return trace.get_tracer(name)


_tracer = trace.get_tracer("modelmesh")


@contextmanager
def span(name: str, **attributes: AttrValue | None) -> Iterator[Span]:
    """A child span of the current one. ``None`` attributes are dropped. An exception marks the
    span as an error with the exception type only, never its message (it may echo input)."""
    with _tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as current:
        set_attributes(current, **attributes)
        try:
            yield current
        except BaseException as exc:
            current.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            current.set_attribute("error.type", type(exc).__name__)
            raise


def start_span(name: str, **attributes: AttrValue | None) -> Span:
    """A started child span that the caller ends (for spans that cannot be a ``with`` block)."""
    started = _tracer.start_span(name, record_exception=False, set_status_on_exception=False)
    set_attributes(started, **attributes)
    return started


def end_attempt_span(target: Span, error_kind: str | None, http_status: int | None) -> None:
    """End a provider attempt span with its outcome (``success`` or the error kind)."""
    set_attributes(
        target,
        modelmesh__outcome=error_kind or "success",
        http__response__status_code=http_status,
    )
    if error_kind is not None:
        target.set_status(Status(StatusCode.ERROR, error_kind))
        target.set_attribute("error.type", error_kind)
    target.end()


def set_attributes(target: Span | None = None, **attributes: AttrValue | None) -> None:
    """Set attributes on ``target`` (default: the current span), skipping ``None`` values.
    Keys use ``__`` for dots: ``modelmesh__request_id`` → ``modelmesh.request_id``."""
    current = target if target is not None else trace.get_current_span()
    if not current.is_recording():
        return
    for key, value in attributes.items():
        if value is not None:
            current.set_attribute(key.replace("__", "."), value)


def add_event(name: str, **attributes: AttrValue | None) -> None:
    current = trace.get_current_span()
    if current.is_recording():
        attrs: dict[str, Any] = {
            k.replace("__", "."): v for k, v in attributes.items() if v is not None
        }
        current.add_event(name, attrs)
