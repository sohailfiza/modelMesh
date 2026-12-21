"""Prometheus metrics (ADR-0012). Metric names are prefixed ``mm_``."""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

HTTP_REQUESTS = Counter(
    "mm_http_requests_total",
    "HTTP requests handled, by route template and status code.",
    ["method", "route", "status"],
)
HTTP_LATENCY = Histogram(
    "mm_http_request_duration_seconds",
    "End-to-end HTTP request latency as seen by the API process.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)
AUTH_FAILURES = Counter(
    "mm_auth_failures_total",
    "Failed authentication attempts.",
    ["kind", "reason"],
)
DEPENDENCY_ERRORS = Counter(
    "mm_dependency_errors_total",
    "Errors talking to infrastructure dependencies.",
    ["dependency", "operation"],
)


def render_latest() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST
