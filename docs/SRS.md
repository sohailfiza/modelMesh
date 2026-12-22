# Software Requirements Specification: ModelMesh

_Last updated: 2026-12-22 (end of Phase 9)._

Requirements are numbered for traceability. **Status**: ✅ implemented and verified by the named
tests or measurement · 🟡 partial · ⏳ not implemented. Design detail is in [HLD.md](HLD.md) and
[LLD.md](LLD.md); API contracts in [API_DESIGN.md](API_DESIGN.md).

## 1. Functional requirements

### 1.1 Gateway API

| ID | Requirement | Status | Verification |
|---|---|---|---|
| FR-GW-1 | `POST /v1/chat/completions` accepts OpenAI-compatible requests and returns OpenAI-compatible responses | ✅ | `test_gateway.py` |
| FR-GW-2 | Streaming responses as Server-Sent Events, ending with `[DONE]`; mid-stream failures send an error event | ✅ | `test_gateway.py`, `test_stream_real_socket.py` |
| FR-GW-3 | `GET /v1/models` lists models the key may use | ✅ | `test_gateway.py` |
| FR-GW-4 | `GET /v1/usage` returns usage for the key's project | ✅ | `test_usage_analytics.py` |
| FR-GW-5 | `GET /health` (liveness) and `GET /ready` (dependencies) | ✅ | `test_ops.py` |
| FR-GW-6 | Every response carries a request ID; errors use one structured schema | ✅ | `test_gateway.py`, `test_failure_modes.py` |
| FR-GW-7 | Idempotency keys replay a completed response and reject concurrent duplicates | ✅ | `test_idempotent_replay` |
| FR-GW-8 | Request bodies over the configured size are rejected with 413 | ✅ | `tests/unit/test_observability.py`, `test_ops.py` |
| FR-GW-9 | Tool / function calling | ⏳ | |

### 1.2 Providers

| ID | Requirement | Status | Verification |
|---|---|---|---|
| FR-PR-1 | One provider interface: list models, complete, stream, normalize responses, errors and usage | ✅ | `tests/unit/providers` |
| FR-PR-2 | Adapters for OpenAI, Anthropic and Gemini | 🟡 | Mock-tested; live tests never run |
| FR-PR-3 | Timeouts per attempt and an overall deadline | ✅ | `test_timeout_*`, `test_request_deadline` |
| FR-PR-4 | Provider credentials never reach clients, logs or traces | ✅ | redaction tests, `test_tracing.py` |
| FR-PR-5 | A mock provider with configurable latency and faults | ✅ | used across suites |

### 1.3 Routing and reliability

| ID | Requirement | Status | Verification |
|---|---|---|---|
| FR-RT-1 | Strategies: explicit, priority, lowest cost, lowest latency, availability, capability, weighted, policy | ✅ | `tests/unit/routing` |
| FR-RT-2 | Every routing decision is stored with an explanation (candidates, rejections, reasons) | ✅ | `test_gateway.py` |
| FR-RT-3 | Quality-aware routing only with evaluation data | ⏳ | |
| FR-RL-1 | Retries with exponential backoff, jitter and `Retry-After` | ✅ | `tests/unit/reliability` |
| FR-RL-2 | Circuit breakers (closed, open, half-open) per deployment, shared across replicas | ✅ | `test_breaker_redis.py` |
| FR-RL-3 | Fallback only to candidates allowed by the tenant's policy and budget | ✅ | `test_cross_provider_fallback_can_be_denied`, `test_budget_denied_candidate_is_skipped_for_a_cheaper_fallback` |

### 1.4 Usage, cost, limits and budgets

| ID | Requirement | Status | Verification |
|---|---|---|---|
| FR-US-1 | Usage record per request: tokens (input, output, cached), provider, model, tenant, project, cost, currency, pricing version, usage source | ✅ | `test_usage_analytics.py`, `test_billing.py` |
| FR-US-2 | Versioned pricing registry; recalculation after corrections | ✅ | `test_billing.py`, `test_usage_analytics.py`, `test_admin_catalog_policies.py` |
| FR-US-3 | Cost per request, tenant, project, model, day, month, successful request | ✅ | analytics tests |
| FR-LM-1 | Rate limits at global, organization, project, API-key and end-user scope: RPM, TPM, daily, monthly, concurrency | ✅ | `test_rate_limits.py`; 100 RPM benchmark |
| FR-LM-2 | Budget reservation before the call, settlement after, release on failure | ✅ | `test_budgets.py` |
| FR-LM-3 | No request proceeds once a hard budget is reached; concurrent requests cannot significantly overspend | ✅ | `test_concurrent_reservations_never_overspend` |
| FR-LM-4 | Warning thresholds recorded and exported | 🟡 | Recorded and metered; no notification delivery |

### 1.5 Caching

| ID | Requirement | Status | Verification |
|---|---|---|---|
| FR-CA-1 | Exact cache keyed on model and all generation parameters, per tenant | ✅ | `test_cache.py` |
| FR-CA-2 | Semantic cache with embeddings and a configurable threshold | ✅ | `test_cache.py` (hash embedder), `-m embeddings` (real model) |
| FR-CA-3 | No approximate answers for unsafe or non-deterministic requests | ✅ | `test_caching.py` |
| FR-CA-4 | Cache disabled per request, model or tenant; invalidation | ✅ | `test_cache.py` |
| FR-CA-5 | Hit and miss metrics | ✅ | `mm_cache_requests_total` |

### 1.6 Evaluation, experiments, prompts

| ID | Requirement | Status | Verification |
|---|---|---|---|
| FR-EV-1 | Versioned datasets and cases | ✅ | `test_evaluation.py` |
| FR-EV-2 | Runs over several models with concurrent workers, independent of the gateway request path | ✅ | `test_evaluation.py`, `test_job_queue.py` |
| FR-EV-3 | Metrics: exact match, accuracy, JSON schema validity, semantic similarity, latency, tokens, cost, failure rate | ✅ | `tests/unit/test_evaluation.py` |
| FR-EV-4 | LLM-as-a-judge with rubric, judge model and prompt version stored, limitations reported | ✅ | `test_evaluation.py` |
| FR-EV-5 | Comparison reports with confidence intervals and paired tests | ✅ | unit statistics tests |
| FR-EX-1 | Experiments with traffic allocation and recorded, reproducible assignments | ✅ | `test_experiments.py` |
| FR-EX-2 | No winner on insufficient samples | ✅ | `test_experiments.py` |
| FR-PM-1 | Prompt templates, immutable published versions, labels, rollback, testing | ✅ | `test_prompts.py` |
| FR-PM-2 | Prompt version recorded on every request and evaluation that uses it | ✅ | `test_prompts.py` |

### 1.7 Tenancy and administration

| ID | Requirement | Status | Verification |
|---|---|---|---|
| FR-TN-1 | Organizations → projects → API keys → usage | ✅ | `test_organizations.py`, `test_projects_and_keys.py` |
| FR-TN-2 | API keys hashed; plaintext shown once; revocation | ✅ | `test_projects_and_keys.py` |
| FR-TN-3 | RBAC (owner, admin, developer, viewer; platform admin) | ✅ | role tests across suites |
| FR-TN-4 | No tenant can read another tenant's data | ✅ | `test_tenant_isolation.py`, `test_rls.py` |
| FR-TN-5 | Audit log of admin mutations | ✅ | `test_system_admin.py` |
| FR-DB-1 | Dashboard with the 18 specified pages showing persisted data | ✅ | Vitest page tests; manual Chromium check |

## 2. Non-functional requirements

| ID | Requirement | Status | Evidence |
|---|---|---|---|
| NFR-1 | Gateway overhead p50 in low single-digit ms per cache miss, excluding provider time | ✅ at low load | 1 ms server-recorded at one client ([BENCHMARKS.md](BENCHMARKS.md)) |
| NFR-2 | Stateless API that scales horizontally | 🟡 | Designed so (shared state in Redis and Postgres); multi-replica not measured |
| NFR-3 | Redis outage: gateway keeps serving; hard budgets fail closed | ✅ | `test_failure_modes.py` |
| NFR-4 | Postgres outage: structured 503, no internals leaked | ✅ | `test_database_outage_is_a_structured_503` |
| NFR-5 | Never log secrets, passwords or authorization headers | ✅ | redaction tests |
| NFR-6 | Prompts and outputs not stored unless enabled; never in traces | ✅ | `test_payloads_retention.py`, `test_tracing.py` |
| NFR-7 | Configurable retention | ✅ | `test_payloads_retention.py` |
| NFR-8 | Distributed tracing with correlation IDs | ✅ | `test_tracing.py`; Jaeger check |
| NFR-9 | Test suite needs no paid keys | ✅ | default `pytest` run |
| NFR-10 | Type-checked (`mypy --strict`) and linted | ✅ | `make check` |
| NFR-11 | CI on every push | ✅ | GitHub Actions; first run green on 2026-12-22 ([run](https://github.com/sohailfiza/modelMesh/actions/runs/51012026196)) |
