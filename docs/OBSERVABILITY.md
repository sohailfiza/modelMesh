# Observability Guide

_Last updated: 2026-12-22 (Phase 9)._ Decisions: [ADR-0012](adr/0012-observability-stack.md).

ModelMesh emits three correlated signals:

| Signal | Technology | Where |
|---|---|---|
| Traces | OpenTelemetry SDK, OTLP/HTTP export | Any OTLP collector; Jaeger in the Compose `observability` profile |
| Metrics | `prometheus_client` | `GET /metrics` on the API (port 8000), worker on port 9101 |
| Logs | structlog JSON on stdout | Container logs; carry `request_id`, `trace_id`, `span_id` |

Every gateway request has one correlation ID, the same value everywhere: the
`X-ModelMesh-Request-ID` response header, `modelmesh.request_id` in the response body, the
`request_id` in logs, the `modelmesh.request_id` span attribute, and the `id` of the request-log
row shown on the dashboard. A client's own `X-Request-ID` (if it matches a safe pattern) is
echoed and stored as `client_request_id` (checked against the running stack on 2026-12-22). Joining from any of them to the others is a lookup, not a search.

## Running the local stack

```bash
# .env
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318

docker compose --profile observability up -d
```

- Jaeger UI: http://localhost:16686 (service `modelmesh-api`, and `modelmesh-worker` for jobs).
- Prometheus: http://localhost:9090 (targets `modelmesh-api` and `modelmesh-worker`, alert
  rules from `infra/prometheus/alerts.yml`).
- With no `OTEL_EXPORTER_OTLP_ENDPOINT`, spans are created but not exported. Metrics and logs do
  not depend on it.

Sampling uses the standard OTel variables (`OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG`),
default always-on. For busy deployments use `parentbased_traceidratio` with a ratio such as
`0.1`; with export on, the benchmark at 16 concurrent clients dropped from about 112 to about
97 req/s ([BENCHMARKS.md](BENCHMARKS.md)).

## Traces

### Structure of a gateway request

```mermaid
flowchart TD
  A["POST /v1/chat/completions (server span)<br/>modelmesh.* summary attributes"] --> B[auth: SELECT api_keys / Redis GET]
  A --> C["modelmesh.route<br/>strategy, candidates, rejected"]
  A --> D["modelmesh.rate_limit<br/>Redis EVALSHA"]
  A --> E["modelmesh.cache.lookup<br/>result, similarity"]
  A --> F["modelmesh.budget.open<br/>Redis EVALSHA"]
  A --> G["modelmesh.provider.attempt (one per attempt)<br/>gen_ai.system, gen_ai.request.model, outcome"]
  G --> H[HTTPX client span → provider]
  A --> I[request log: INSERT requests, attempts, usage]
```

A trace typically has about 40 spans (each SQL statement and Redis command is its own span).

### Instrumentation

| Layer | How |
|---|---|
| FastAPI | `FastAPIInstrumentor`; request and response headers are **not** captured |
| SQLAlchemy | One `EngineTracer` per engine (the global instrumentor only instruments the first engine it sees), plus a connection-pool usage metric |
| Redis | `RedisInstrumentor.instrument_client`; command arguments are replaced with `?` |
| HTTPX (providers) | `HTTPXClientInstrumentor.instrument_client` on each provider client |
| Gateway | Custom spans `modelmesh.route`, `modelmesh.rate_limit`, `modelmesh.cache.lookup`, `modelmesh.budget.open` |
| Reliability | `modelmesh.provider.attempt` per attempt; events `candidate_skipped` (circuit open, budget) |
| Worker | `modelmesh.job` per job with `job_id`, `job_kind`, `job_attempt`, `job_outcome` |

### Summary attributes on the request span

`modelmesh.request_id`, `organization_id`, `project_id`, `source` (`gateway`, `evaluation`, `prompt_test`),
`stream`, `requested_model`, `prompt_version_id`, `experiment_id`, then at the end `status`,
`error_code`, `final_provider`, `final_model_id`, `cache_result`, `fallback_used`, `attempts`,
`input_tokens`, `output_tokens`, `cost_usd`, `gateway_overhead_ms`.

### Privacy rules for spans

- Never: prompt or response text, `end_user`, request `metadata`, headers, API keys, Redis
  values, SQL parameters.
- Errors record the exception **type** and the normalized error kind, never the message (vendor
  messages can echo prompt content).
- A tracing test sends a unique canary string and a real API key and asserts that neither
  appears in any attribute or event of any exported span. Adding `end_user` to the span
  attributes made that test fail, as intended.

## Metrics

All names start with `mm_`. Label values are bounded: providers and models come from the
registry, never from client input.

| Area | Metrics |
|---|---|
| HTTP | `mm_http_requests_total{method,route,status}`, `mm_http_request_duration_seconds` (route = template, not raw path) |
| Gateway | `mm_gateway_requests_total{endpoint,status,stream}`, `mm_gateway_overhead_seconds` |
| Providers | `mm_provider_attempts_total{provider,model,outcome}`, `mm_provider_latency_seconds`, `mm_retries_total`, `mm_fallbacks_total` |
| Routing | `mm_routing_decisions_total{strategy,policy_scope}`, `mm_routing_rejections_total{reason}` |
| Circuit breakers | `mm_circuit_state{key}` (0 closed, 1 half-open, 2 open), `mm_circuit_transitions_total` |
| Usage and cost | `mm_tokens_total{provider,model,direction}`, `mm_cost_usd_total{provider,model}` |
| Limits and budgets | `mm_rate_limit_rejections_total{scope,limit}`, `mm_budget_rejections_total`, `mm_budget_threshold_crossings_total`, `mm_budget_reservations_expired_total` |
| Cache | `mm_cache_requests_total{layer,result}` (layer exact, semantic or all; result hit, miss, unavailable or bypass), `mm_cache_similarity`, `mm_cache_semantic_rows_expired_total` |
| Jobs and evaluation | `mm_jobs_processed_total{kind,outcome}`, `mm_job_duration_seconds`, `mm_eval_results_total{outcome}` |
| Data lifecycle | `mm_request_log_failures_total`, `mm_retention_rows_deleted_total{table}` |
| Dependencies and auth | `mm_dependency_errors_total{dependency,operation}`, `mm_auth_failures_total{kind,reason}` |

`mm_cost_usd_total` is an estimate from the pricing registry, for alerting on spend rate. Billing
figures come from usage records in Postgres.

### Useful queries

```promql
# Gateway error ratio (5 min)
sum(rate(mm_gateway_requests_total{status="error"}[5m])) / sum(rate(mm_gateway_requests_total[5m]))

# Gateway overhead p95 (excludes provider time)
histogram_quantile(0.95, sum by (le) (rate(mm_gateway_overhead_seconds_bucket[5m])))

# Provider latency p95 by provider
histogram_quantile(0.95, sum by (provider, le) (rate(mm_provider_latency_seconds_bucket[5m])))

# Failure share per provider
sum by (provider) (rate(mm_provider_attempts_total{outcome!="success"}[5m]))
  / sum by (provider) (rate(mm_provider_attempts_total[5m]))

# Open circuits
max by (key) (mm_circuit_state) == 2

# Cache hit ratio (exact + semantic hits over cacheable lookups; every lookup counts once
# on the exact layer, and semantic is consulted only after an exact miss)
sum(rate(mm_cache_requests_total{result="hit"}[15m]))
  / sum(rate(mm_cache_requests_total{layer="exact", result=~"hit|miss"}[15m]))

# Spend rate in USD per hour, by model
sum by (model) (rate(mm_cost_usd_total[1h])) * 3600

# Rate-limit rejections by scope
sum by (scope) (rate(mm_rate_limit_rejections_total[5m]))
```

### Alert rules (`infra/prometheus/alerts.yml`)

| Alert | Condition | Severity |
|---|---|---|
| GatewayErrorRateHigh | > 5 % of gateway requests fail for 10 min (with traffic above 0.1 req/s) | page |
| GatewayOverheadP95High | Gateway overhead p95 > 100 ms for 15 min | ticket |
| CircuitOpen | A breaker open for 5 min | ticket |
| ProviderErrorsElevated | > 20 % of one provider's attempts fail for 10 min | ticket |
| RequestLogWritesFailing | Any request-log write failed in 10 min (rows are lost) | page |
| DependencyErrors | > 10 Redis or Postgres errors in 5 min | ticket |
| JobsFailing | Any job failed in 30 min | ticket |
| WorkerDown | The worker's metrics endpoint is unreachable for 5 min | page |

The thresholds are starting points, not tuned against production traffic. Alertmanager routing
is not configured; Prometheus shows firing alerts in its UI.

## Logs

- JSON lines with `timestamp`, `level`, `logger`, `event`, `request_id`, `trace_id`, `span_id`.
- Secrets are masked by key name and by value pattern ([SECURITY.md](SECURITY.md#logging-tracing-and-data-retention)).
- Prompt and response text is never logged.
- `LOG_LEVEL` controls verbosity; `LOG_JSON=false` gives readable console output for development.

## Health endpoints

| Endpoint | Meaning |
|---|---|
| `GET /health` | Process is up (liveness). |
| `GET /ready` | Database reachable and at the migration head, Redis reachable, tenant RLS role usable. Redis down → `degraded` with 200; database or RLS failure → 503. |
| `GET /admin/v1/system/health` | Dashboard view: readiness checks, per-model circuit state, rolling router stats, job-queue counts. |

## Verified so far

- A live request exported to Jaeger 2.23 produced one connected trace with the spans above and
  no prompt text (2026-12-22, local).
- Prometheus scraped both targets and loaded all 8 rules.
- **Not verified:** a managed tracing backend, Alertmanager notifications, Grafana dashboards
  (none are shipped yet).
