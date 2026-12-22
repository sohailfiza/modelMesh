# Product Requirements Document: ModelMesh

_Last updated: 2026-12-22. Status reflects the code at the end of Phase 9._

## 1. Problem

Teams building on large language models end up with:

- provider SDKs and keys scattered across services;
- no shared view of spend per team or product;
- outages at one vendor that become outages of their product;
- model and prompt changes shipped on intuition, because there is no repeatable way to compare
  models on their own data.

## 2. Product

ModelMesh is a self-hosted AI gateway and evaluation platform. Applications call one
OpenAI-compatible API; ModelMesh authenticates the caller, applies the organization's policies
and limits, routes to a provider, retries or falls back on failure, records tokens and cost, and
caches safe repeats. Separately, teams evaluate models and prompts on versioned datasets and run
A/B experiments on live traffic.

## 3. Users

| Persona | Needs |
|---|---|
| Application developer | One API and one key; streaming; predictable errors; no vendor lock-in |
| Platform / infra engineer | Routing and fallback policies, limits, budgets, observability, self-hosting |
| Engineering manager / finance | Spend by team, project and model; hard budgets |
| ML / prompt engineer | Datasets, model comparisons with statistics, prompt versions, experiments |
| Security reviewer | Tenant isolation, key handling, data retention, audit trail |

## 4. Goals

1. Drop-in OpenAI-compatible chat API (streaming and non-streaming) across OpenAI, Anthropic
   and Gemini.
2. Deterministic, explainable routing with policy-driven fallback that never violates tenant
   restrictions.
3. Accurate token and cost accounting with versioned pricing.
4. Rate limits and hard budgets that hold under concurrency.
5. Evaluation and experiments that refuse to declare winners without enough evidence.
6. Multi-tenant isolation strong enough for separate customers on one deployment.
7. Operable: traces, metrics, health checks, documented failure behaviour.

## 5. Non-goals (v1)

- Hosting or fine-tuning models.
- Real billing or payment collection (cost figures are estimates for budgets and reporting).
- An LLM in the routing decision path.
- Executing tools or acting on model output.
- Microservices or a managed SaaS offering.

## 6. Features and status

✅ implemented and tested · 🟡 partial · ⏳ planned

| Feature | Status | Notes |
|---|---|---|
| OpenAI-compatible `/v1/chat/completions`, `/v1/models`, `/v1/usage` | ✅ | SSE streaming, request IDs, structured errors |
| OpenAI, Anthropic, Gemini adapters | 🟡 | Mock-tested against documented request and response shapes; never run against the live APIs |
| Mock providers with fault injection | ✅ | Run everything without paid keys |
| Routing strategies (explicit, priority, cost, latency, availability, capability, weighted, policy) | ✅ | Each decision stores an explanation |
| Quality-aware routing | ⏳ | Evaluation data exists; not wired into routing |
| Retries, circuit breakers, fallback, idempotency keys | ✅ | |
| Token and cost accounting, pricing registry, recalculation | ✅ | Provider-reported vs estimated usage distinguished |
| Rate limits (global, org, project, key, end user; RPM, TPM, daily, monthly, concurrency) | ✅ | Redis Lua; measured exact at 100 RPM |
| Budgets with reservation and settlement | ✅ | Concurrent reservations never overspend (tested) |
| Exact and semantic cache | ✅ | Local embeddings; deterministic requests only |
| Evaluation datasets, runs, metrics, LLM-as-a-judge, comparison reports | ✅ | Bootstrap CIs, Wilson intervals, McNemar tests |
| Prompt management (versions, labels, rollback, rendering) | ✅ | Published versions immutable |
| A/B experiments with feedback | ✅ | No winner on insufficient samples |
| Multi-tenancy, RBAC, API keys, audit log | ✅ | Plus Postgres row-level security |
| Admin dashboard (18 pages) | ✅ | Real persisted data only |
| OpenTelemetry tracing, Prometheus metrics, alert rules | ✅ | Export verified with local Jaeger |
| Opt-in payload logging and retention | ✅ | Off by default |
| Tool calling, `/v1/embeddings`, BYOK, more providers | ⏳ | See [ROADMAP.md](ROADMAP.md) |

## 7. Success measures (targets, not results)

| Measure | Target | Current evidence |
|---|---|---|
| Gateway overhead p50 per cache miss, excluding provider time (HLD §8) | Low single-digit ms | Met at low load: server-recorded p50 1 ms with one client (client-observed total 10 ms including HTTP, auth and the log write). Under saturation of one process it grows with queueing: 19 ms at 16 clients, 53 ms at 64 ([BENCHMARKS.md](BENCHMARKS.md)) |
| Rate-limit accuracy | Exact at the configured limit | 100 of 300 admitted at 100 RPM |
| Budget overspend under concurrency | None beyond one in-flight reservation | Integration test of concurrent reservations |
| Cross-tenant data exposure | None | Isolation suite + RLS tests |
| Time to first request for a new developer | < 15 minutes with Compose | Not measured with a real new user |

## 8. Risks

| Risk | Mitigation |
|---|---|
| Vendor API changes break adapters | Adapters isolated behind one interface; live smoke tests (to be run) |
| Pricing data goes stale | Versioned prices with effective dates; recalculation of stored costs |
| Judge scores mistaken for truth | Reports label judge scores as model opinions and list limitations |
| Retaining prompts creates privacy exposure | Payload logging off by default; redaction; expiry; role-gated access |
| Single-process throughput | Stateless API scales horizontally; measured limits documented |
