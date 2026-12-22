"""Prometheus metrics (ADR-0012). Metric names are prefixed ``mm_``."""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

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


# --- Gateway / routing / reliability -------------------------------------------------------
# Label values are bounded: providers and model refs come from the registry, never from clients.

GATEWAY_REQUESTS = Counter(
    "mm_gateway_requests_total",
    "Gateway requests by outcome.",
    ["endpoint", "status", "stream"],
)
PROVIDER_ATTEMPTS = Counter(
    "mm_provider_attempts_total",
    "Provider call attempts by outcome (success or ProviderErrorKind).",
    ["provider", "model", "outcome"],
)
PROVIDER_LATENCY = Histogram(
    "mm_provider_latency_seconds",
    "Provider call latency (successful non-stream calls; time to first event for streams).",
    ["provider", "model"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128),
)
GATEWAY_OVERHEAD = Histogram(
    "mm_gateway_overhead_seconds",
    "Gateway time excluding provider calls.",
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1),
)
ROUTING_DECISIONS = Counter(
    "mm_routing_decisions_total", "Routing decisions.", ["strategy", "policy_scope"]
)
ROUTING_REJECTIONS = Counter(
    "mm_routing_rejections_total", "Candidates rejected by routing filters.", ["reason"]
)
RETRIES = Counter("mm_retries_total", "Retries of a provider call.", ["provider", "error_kind"])
FALLBACKS = Counter("mm_fallbacks_total", "Requests answered by a fallback candidate.")
TOKENS = Counter("mm_tokens_total", "Tokens processed.", ["provider", "model", "direction"])
CIRCUIT_STATE = Gauge(
    "mm_circuit_state", "Circuit breaker state (0 closed, 1 half-open, 2 open).", ["key"]
)
CIRCUIT_TRANSITIONS = Counter(
    "mm_circuit_transitions_total",
    "Circuit breaker transitions.",
    ["key", "from_state", "to_state"],
)
REQUEST_LOG_FAILURES = Counter(
    "mm_request_log_failures_total", "Request-log writes that failed (response still served)."
)
RATE_LIMIT_REJECTIONS = Counter(
    "mm_rate_limit_rejections_total", "Requests rejected by a rate limit.", ["scope", "limit"]
)
BUDGET_REJECTIONS = Counter(
    "mm_budget_rejections_total",
    "Candidates or requests denied by a hard budget.",
    ["scope", "period"],
)
BUDGET_THRESHOLD_CROSSINGS = Counter(
    "mm_budget_threshold_crossings_total",
    "Budget warning thresholds crossed (once per budget, period and threshold).",
    ["scope", "period", "threshold"],
)
BUDGET_RESERVATIONS_EXPIRED = Counter(
    "mm_budget_reservations_expired_total", "Reservations released by the reaper after TTL."
)
COST_USD = Counter(
    "mm_cost_usd_total", "Estimated spend in USD (from usage records).", ["provider", "model"]
)
CACHE_REQUESTS = Counter(
    "mm_cache_requests_total",
    "Response cache lookups by layer (exact | semantic | all) and result "
    "(hit | miss | unavailable | bypass).",
    ["layer", "result"],
)
CACHE_SIMILARITY = Histogram(
    "mm_cache_similarity",
    "Cosine similarity of semantic cache hits.",
    buckets=(0.5, 0.8, 0.85, 0.9, 0.93, 0.95, 0.97, 0.98, 0.99, 0.995, 1.0),
)
CACHE_STORE_ROWS_EXPIRED = Counter(
    "mm_cache_semantic_rows_expired_total", "Expired semantic cache rows deleted by maintenance."
)
JOBS_PROCESSED = Counter(
    "mm_jobs_processed_total",
    "Background jobs finished, by kind and outcome (succeeded | retry | failed | lost).",
    ["kind", "outcome"],
)
JOB_DURATION = Histogram(
    "mm_job_duration_seconds",
    "Background job handler duration.",
    ["kind"],
    buckets=(0.1, 0.5, 1, 5, 15, 60, 300, 900, 3600),
)
EVAL_RESULTS = Counter(
    "mm_eval_results_total", "Evaluation (case, target) results written.", ["outcome"]
)
RETENTION_ROWS_DELETED = Counter(
    "mm_retention_rows_deleted_total",
    "Rows deleted by the retention job (requests cascade to attempts, usage and payloads).",
    ["table"],
)
