# ModelMesh: Project Description for Resume and Interviews

_Every number below was measured or counted in this repository on 2026-12-22. Benchmarks are
from one laptop with mock providers; see [BENCHMARKS.md](BENCHMARKS.md) for the method. Nothing
here claims production traffic, real users, uptime, or cost savings._

## One-paragraph overview

ModelMesh is a self-hosted AI gateway and LLM evaluation platform. Applications call one
OpenAI-compatible API (streaming and non-streaming); the gateway authenticates the API key,
applies the tenant's routing policy, rate limits and budget, routes deterministically across
OpenAI, Anthropic and Gemini adapters, retries and falls back with per-model circuit breakers,
caches deterministic requests (exact and semantic), and records tokens and cost against a
versioned pricing registry. A separate evaluation engine runs versioned datasets across models
on a Postgres job queue and produces statistical comparison reports; prompts are versioned and
A/B experiments run on live traffic. A React dashboard shows only persisted data.

## Architecture

```mermaid
flowchart LR
  C[Client] --> GW["FastAPI gateway<br/>auth · policy · limits · budget · cache · route"]
  GW --> RE["Reliability<br/>retry · breaker · fallback"]
  RE --> P1[OpenAI] & P2[Anthropic] & P3[Gemini] & P4[Mock]
  GW <--> R[(Redis<br/>limits · budgets · breakers · cache)]
  GW --> PG[(Postgres + pgvector<br/>tenants · requests · usage · evals)]
  W["Worker<br/>evaluations · maintenance · retention"] --> PG
  D[React dashboard] --> GW
```

Modular monolith: one API process type and one worker type sharing a codebase, Postgres as the
source of truth, Redis for hot state ([ADR-0001](adr/0001-modular-monolith.md)).

## Technology

Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2 (async), Alembic, HTTPX, PostgreSQL 16 with
pgvector, Redis 7 (Lua scripts), FastEmbed (local ONNX embeddings), OpenTelemetry, Prometheus,
structlog; React 19, TypeScript, Vite, Tailwind CSS, Recharts, TanStack Query; Docker Compose,
GitHub Actions CI, pytest, Ruff, mypy `--strict`.

## Size and verification

| Item | Count |
|---|---|
| Backend application code | ~21,600 lines of Python (raw line count) |
| Backend tests | ~10,100 lines; 566 tests in the default run (348 unit, 218 integration) + 11 opt-in |
| Dashboard | ~7,100 lines of TypeScript/TSX; 29 Vitest tests; 18 pages |
| Database migrations | 8 Alembic revisions, tested for upgrade and downgrade |
| Static checks | Ruff and `mypy --strict` clean across `app` and `tests` |
| Coverage | 94 % branch coverage of the backend (clean checkout, CI configuration) |
| CI | GitHub Actions: lint, types, 566 tests on Postgres + Redis, dashboard checks, dependency audits (pip-audit, npm audit, also weekly), both images; green |

## Resume bullets (verified)

- Built a multi-provider LLM gateway (FastAPI, async SQLAlchemy, Redis) exposing an
  OpenAI-compatible chat API with SSE streaming over OpenAI, Anthropic and Gemini adapters
  implemented directly on HTTPX behind one provider interface; 566 automated tests run without
  any paid API key.
- Designed deterministic, explainable model routing (7 pluggable strategies: explicit,
  priority, capability, lowest cost, lowest latency, availability, weighted; selected by
  tenant or platform policy) with retries, exponential backoff with jitter, `Retry-After`
  handling, Redis-backed circuit breakers shared across replicas, and policy- and budget-aware
  fallback.
- Implemented distributed rate limiting (RPM, TPM, daily, monthly, concurrency at five scopes)
  in Redis Lua; under a 300-request burst against a 100 RPM limit exactly 100 requests were
  admitted, and a 5-request concurrency limit never exceeded 5 in flight.
- Built budget enforcement with reservation, settlement and release semantics so concurrent
  requests cannot overspend a hard limit, plus token and cost accounting against a versioned
  pricing registry with recalculation.
- Added exact and semantic response caching (pgvector + local ONNX embeddings) restricted to
  deterministic requests and isolated per tenant, model and prompt version.
- Built an LLM evaluation engine: versioned datasets, concurrent multi-model runs on a Postgres
  `SKIP LOCKED` job queue, deterministic metrics and rubric-based LLM-as-a-judge, and comparison
  reports with bootstrap confidence intervals and McNemar tests that withhold a winner on
  insufficient data.
- Enforced multi-tenant isolation in two layers (service-level scoping and Postgres row-level
  security with transaction-local role switching), with a test showing the control query leaks
  when RLS is disabled.
- Instrumented the platform with OpenTelemetry (FastAPI, SQLAlchemy, Redis, HTTPX and custom
  gateway spans) and Prometheus metrics with alert rules, with a test that a canary prompt and
  API key never appear in any span.
- Profiled and benchmarked the gateway: about 1 ms server-side overhead at p50 and 10 ms
  client-observed p50 with one client against a mock provider, one process sustaining about
  110–120 requests/s on a laptop; used the measurements to reject a background-write
  optimisation that lowered single-request latency but reduced throughput.

## Engineering decisions worth discussing

| Decision | Trade-off |
|---|---|
| Raw HTTPX adapters instead of vendor SDKs ([ADR-0002](adr/0002-httpx-provider-adapters.md)) | Uniform timeouts, retries and error mapping; cost: tracking vendor API changes by hand |
| Reserve worst-case cost before the call ([ADR-0005](adr/0005-budget-reservations.md)) | No concurrent overspend; cost: near the limit, large `max_tokens` requests are refused even if they would have fit |
| Deterministic routing, no LLM in the path ([ADR-0006](adr/0006-deterministic-routing.md)) | Explainable and cheap; quality-aware routing waits for evaluation data |
| Semantic cache matches only the final user turn, everything else exact ([ADR-0009](adr/0009-semantic-cache.md)) | Fewer hits, but no wrong answers in multi-turn conversations |
| Postgres job queue instead of Celery ([ADR-0008](adr/0008-postgres-job-queue.md)) | One less system to run; fine at this scale |
| Hard budgets fail closed when Redis is down | Safety over availability for paying tenants; configurable |
| Retention off by default | Deleting billing and audit history silently is riskier than keeping it |
| Synchronous request-log writes | Measured: background writes cut c=1 latency but lost throughput under load and risk losing rows on crash |

## Distributed-systems problems solved

- **Concurrent budget spend**: atomic Lua reservation of worst-case cost, settlement to actual
  usage, and a reaper for reservations orphaned by crashes.
- **Shared circuit-breaker state** across replicas with limited half-open probes, plus an
  in-process fallback when Redis is unavailable.
- **Rate-limit correctness**: check-all-then-increment in one script so a rejected request does
  not consume quota at other scopes.
- **Idempotency**: duplicate requests replay the stored response; concurrent duplicates are
  rejected while the first is in flight.
- **Pool-safe RLS**: transaction-local settings via `set_config(..., true)` so pooled connections
  never leak a tenant scope.

## Bugs found by testing and measurement

- Log redaction hid token **counts** because the pattern matched `token`.
- uvicorn's `--forwarded-allow-ips "*"` let clients choose their apparent IP via
  `X-Forwarded-For`, bypassing the login throttle; fixed and covered by tests.
- A dependency audit found 8 advisories in `orjson` with no fixed release; it was removed.
- The global SQLAlchemy OTel instrumentor instrumented only the first engine.

## Interview talking points

1. Walk a request through the gateway: auth cache, routing explanation, limits, budget
   reservation, cache lookup, attempts with retries and fallback, settlement, request log.
2. Why reservations instead of checking spend after the fact, and what happens on crash.
3. How the benchmark separates gateway overhead from provider latency, and why the
   single-process ceiling is queueing rather than gateway logic.
4. Why judge scores are reported as opinions with limitations, and how McNemar and bootstrap
   intervals decide whether a comparison has a winner.
5. Defense in depth for multi-tenancy, and where RLS deliberately does not apply.

## System design questions to prepare

- Scale to 10× traffic: replicas, Redis round-trip consolidation, request-log batching, analytics
  rollups, partitioning `requests` by month.
- Multi-region: where budgets and rate limits become eventually consistent and how much
  overspend that allows.
- Adding tool calling or a new provider without touching routing or reliability code.
- Streaming failures mid-response: what the client sees, what gets billed.

## Honest limitations

- Real provider adapters were never run against the live APIs (no keys were used).
- Benchmarks are single-laptop, single-process, mock-provider numbers.
- No production deployment, users, or traffic.
