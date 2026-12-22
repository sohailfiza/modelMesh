# Testing Strategy

_Last updated: 2026-12-22 (Phase 9)._

No test needs a paid API key. Providers are exercised against recorded-shape HTTP mocks
(`respx`) and the built-in mock provider; real-provider tests are opt-in.

## Layout and counts

| Suite | Location | Count | Needs |
|---|---|---|---|
| Unit | `backend/tests/unit/` | 348 | Nothing (runs in about 3 s) |
| Integration | `backend/tests/integration/` | 218 | Postgres 16 with pgvector, Redis 7 |
| Live providers | `backend/tests/live/test_providers_live.py` | opt-in (`-m live`) | Provider keys; **costs money** |
| Local embeddings | `backend/tests/live/test_fastembed.py` | opt-in (`-m embeddings`) | Downloads the ~130 MB FastEmbed model; free |
| Dashboard | `frontend/src/**/*.test.ts(x)` | 29 | Node 22 (Vitest + Testing Library, mocked API) |

The default run (`-m 'not live and not embeddings'`) collects 566 backend tests.

## Running

```bash
make infra          # Postgres and Redis from Compose (Redis on host port 6380)
make test           # backend: all default tests (add --cov for coverage)
make test-unit      # backend: unit only, no services needed
make check          # backend lint, mypy --strict and tests, then the dashboard checks
make fe-check       # dashboard: tsc, oxlint, vitest

cd backend && uv run pytest -m live          # real providers (set keys first)
cd backend && uv run pytest -m embeddings    # local embedding model
```

Integration tests use `TEST_DATABASE_URL` (default database `modelmesh_test`; its schema is
dropped and re-migrated once per session) and `TEST_REDIS_URL` (database 15) with a per-run key prefix, so they never
touch development data.

## What is covered

### Unit

Provider adapters (request mapping, response and stream normalization, usage extraction, error
normalization, timeouts, retry-after parsing), the router and every strategy, the cost
calculator, rate-limit and budget arithmetic, the circuit breaker state machine, the retry
engine, cache keys and eligibility, evaluation metrics and statistics (bootstrap, Wilson,
McNemar), prompt templating, redaction, cursors and settings validation.

### Integration

| Area | Examples |
|---|---|
| Gateway API | Non-streaming and SSE streaming completions, `GET /v1/models`, `GET /v1/usage`, OpenAI-compatible error bodies, idempotent replay |
| Streaming over a real socket | `test_stream_real_socket.py` serves SSE from a real TCP server and reads it through the OpenAI adapter and the gateway's heartbeat wrapper |
| Tenant isolation | Cross-tenant access to every tenant resource returns 404; every table with `organization_id` must be classified |
| Row-level security | Scoped sessions see one tenant; cross-tenant writes fail; audit log append-only; control run with RLS off leaks |
| Rate limits and budgets | Redis Lua limiter accuracy, no partial increments, concurrency leases, concurrent reservations never overspend |
| Cache | Exact and semantic hits, tenant and model namespaces, invalidation, bypass rules |
| Evaluation | Dataset versions, runs through the job queue, judge scoring, comparison reports |
| Prompts and experiments | Immutable published versions, label moves, deterministic assignment, no winner on small samples |
| Tracing | Connected trace with DB and Redis spans; no prompt text or key in any span; worker job spans |
| Payloads and retention | Off by default, redaction, truncation, role gating, expiry, purge cascades and audit |
| Migrations | Models match migrations; downgrade then upgrade |

### Failure tests (spec §10)

| Failure | Tests |
|---|---|
| Provider timeout | `test_timeout_is_normalized`, `test_timeout_respects_read_timeout`, `test_request_deadline`, `test_deadline_stops_the_loop` |
| Provider rate limit | `test_rate_limit_honors_retry_after`, `test_retry_after_is_honored_as_minimum`, `test_retry_after_longer_than_cap_stops_retrying` |
| Invalid provider response | `test_invalid_success_body_is_invalid_response`, `test_stream_error_chunk_raises`, `test_mid_stream_failure_sends_error_event` |
| Redis outage | `test_gateway_serves_requests_without_redis`, `test_limits_fall_back_to_per_process_when_redis_is_down`, `test_redis_unavailable_with_hard_budget_is_503`, `test_cache_is_bypassed_without_redis`, `test_ready_is_degraded_when_redis_is_down` |
| Database failure | `test_database_outage_is_a_structured_503`, `test_ready_is_not_ready_when_database_is_down`, `test_request_log_failure_does_not_fail_the_response` |
| Circuit breaker activation | `test_circuit_opens_and_requests_skip_the_model`, `test_half_open_failure_reopens_with_doubled_timeout`, `test_concurrent_probes_are_limited_across_replicas` |
| Fallback failure | `test_exhausted_retries_then_fallback`, `test_all_circuits_open`, `test_cross_provider_fallback_can_be_denied`, `test_fallback_disabled_by_policy_or_client` |
| Budget exhaustion | `test_gateway_records_spend_and_denies_when_exhausted`, `test_concurrent_reservations_never_overspend` |
| Duplicate requests | `test_idempotent_replay`, `test_idempotency_in_progress_and_failure_release` |

### Mutation checks

To show that key tests can fail, the protected behaviour was removed once and the test was
confirmed to fail, then the code was restored:

- removing the `organization_id` filter from a service broke the isolation suite;
- turning RLS off made the control query leak another tenant's rows;
- adding `end_user` to span attributes broke the tracing privacy test;
- removing the dashboard's role check broke the viewer-gating test.

## Performance tests

Not part of `pytest`, because their results depend on the machine. Reproducible scripts:

- `benchmarks/gateway_bench.py`: overhead at several concurrency levels, slow provider,
  streaming time to first token, cache hits, rate-limit accuracy, concurrency-limit accuracy.
- `benchmarks/analytics_bench.py`: dashboard and request-log queries on a seeded 1M-row
  database.

Methods and results: [BENCHMARKS.md](BENCHMARKS.md). Correctness parts of these (limit
accuracy, concurrent reservations) also exist as integration tests.

## CI

`.github/workflows/ci.yml` runs lint, format check, mypy, the backend tests with Postgres and
Redis service containers, the dashboard checks, a dependency audit (`pip-audit` and `npm audit`,
see [SECURITY.md](SECURITY.md#dependency-audit-2026-12-22)), and builds both images. It runs on
every push to `main`, on pull requests, weekly (Monday 06:17 UTC), and on demand. It has been validated with
`actionlint`. First run on GitHub, 2026-12-22: all four jobs passed (backend 3 min 32 s, dashboard 30 s,
image builds about 1.5 min each; [run](https://github.com/sohailfiza/modelMesh/actions/runs/51012026196)).

CI installs the backend **without** the optional `semantic` extra, so it also checks that the
code and tests work without FastEmbed. The same configuration run locally from a clean clone
gave 566 passed and 94 % branch coverage.

## Last local run

2026-12-22, before the Phase 9 commit: see [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md)
for the exact counts and anything not run.
