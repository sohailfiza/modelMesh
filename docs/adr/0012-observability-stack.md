# ADR-0012: OTel traces, prometheus_client metrics, structlog JSON logs

**Status:** Accepted (2026-12-22)

## Context
The project needs vendor-neutral tracing, Prometheus-compatible metrics, and correlated
structured logs, with no prompt content leaking into telemetry.

## Decision
- **Traces:** OpenTelemetry SDK with auto-instrumentation for FastAPI, HTTPX, SQLAlchemy and
  Redis, plus custom spans per pipeline step. Spans are exported over OTLP to a collector; the
  exporter is a no-op if no endpoint is configured.
- **Metrics:** `prometheus_client` directly, which is mature and has multiprocess support. OTel
  metrics are not used, which avoids two metric pipelines.
- **Logs:** structlog JSON with `request_id`, `trace_id` and `span_id` processors, plus a
  redaction processor.
- **Span hygiene:** HTTPX instrumentation hooks strip request and response bodies and auth headers.
  Prompt text is never set as a span attribute.

## Consequences
- **+** Works with Jaeger, Tempo, Honeycomb, Datadog and others through OTLP. Grafana dashboards
  can be shipped as JSON.
- **−** Metrics and traces are linked through exemplars only where supported, not natively.
