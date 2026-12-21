"""OpenTelemetry tracing setup.

A tracer provider is always installed so log lines carry trace ids. Spans are exported only when
``OTEL_EXPORTER_OTLP_ENDPOINT`` is configured.
"""

from __future__ import annotations

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from app.core.settings import Settings

_provider_installed = False


def setup_tracing(app: FastAPI, settings: Settings) -> None:
    global _provider_installed
    if not _provider_installed:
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
        _provider_installed = True

    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls="health,ready,metrics",
        # Never record request/response bodies or headers on spans.
        http_capture_headers_server_request=[],
        http_capture_headers_server_response=[],
    )


def get_tracer(name: str) -> trace.Tracer:
    return trace.get_tracer(name)
