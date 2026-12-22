# ModelMesh

[![CI](https://github.com/sohailfiza/modelMesh/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sohailfiza/modelMesh/actions/workflows/ci.yml)

An AI gateway and evaluation platform. It provides one OpenAI-compatible API in front of OpenAI,
Anthropic and Google Gemini, with:

- deterministic policy-based routing
- retries, circuit breakers and fallbacks
- token and cost accounting
- distributed rate limits and budgets
- exact and semantic caching
- an offline evaluation and benchmarking engine
- A/B experiments and prompt versioning
- multi-tenancy and OpenTelemetry observability

> **Status: Phases 0–9 complete** (never deployed). Implemented:
> - auth, tenancy, RBAC, the audit log, and Postgres row-level security as a second isolation layer
> - OpenAI, Anthropic and Gemini adapters (mock-tested; **not yet run against the live APIs**)
> - the unified chat API with streaming
> - deterministic routing, retries, circuit breakers and fallback
> - usage and cost accounting, Redis rate limits, budget reservations, and analytics
> - exact (Redis) and semantic (pgvector + local embeddings) response caching
> - the evaluation engine: versioned datasets, multi-model runs on a Postgres job queue,
>   deterministic metrics, LLM-as-a-judge, and statistical comparison reports
> - prompt management and A/B experiments on live traffic with feedback
> - the admin dashboard (React, 18 pages)
> - tracing (API, database, Redis, provider calls, jobs), Prometheus metrics and alert rules,
>   opt-in payload logging with retention, and reproducible benchmarks
>
> CI (GitHub Actions) runs lint, type checks, the full test suite against Postgres and Redis, and
> both image builds on every push. See
> [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md): only capabilities marked ✅
> there exist.

## Quick start

```bash
cp .env.example .env
make up            # postgres + redis + migrations + API (:8000) + worker + dashboard (:3000)
docker compose exec -e MODELMESH_ADMIN_PASSWORD='choose-a-long-password' \
    api python -m app.cli create-admin --email you@example.com --org-name "My Org"
curl localhost:8000/ready
```

On first start the API downloads the local embedding model for the semantic cache (about
130 MB, into the `embeddings` volume). Requests are served meanwhile; only semantic caching waits
for the model (`/ready` shows `checks.semantic_cache.embedder`).

Create a project and an API key through the admin API (`POST /admin/v1/auth/login`, then
`POST /admin/v1/orgs/{org_id}/projects` and `.../projects/{id}/api-keys`), and call the gateway.
It works without any paid provider key, using the built-in mock models:

```bash
curl localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MODELMESH_KEY" -H 'content-type: application/json' \
  -d '{"model": "mock/echo", "messages": [{"role": "user", "content": "hello"}]}'
```

Set `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `GEMINI_API_KEY` to enable real providers. The seed
catalog already contains one or two current models per vendor, with prices sourced from each
vendor's pricing page (see [Cost accounting](docs/COST_ACCOUNTING.md)); more can be registered
with `POST /admin/v1/models`. Real requests are billed by the vendor.

Evaluation runs are executed by the `worker` service (`make worker` runs one locally). See
[Evaluation engine](docs/EVALUATION_ENGINE.md) for creating a dataset and comparing models, and
[Prompts and experiments](docs/PROMPTS_AND_EXPERIMENTS.md) for managed prompts and A/B tests.

The dashboard is at http://localhost:3000; sign in with the admin created above. For dashboard
development with hot reload, run `make fe-install` once and then `make fe-dev`
(http://localhost:5173, proxying to the API on :8000). See [Dashboard](docs/DASHBOARD.md).

Traces and metrics: `docker compose --profile observability up -d` with
`OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318` in `.env` starts Jaeger (http://localhost:16686)
and Prometheus (http://localhost:9090). See [Observability](docs/OBSERVABILITY.md).

See the [Development guide](docs/DEVELOPMENT_GUIDE.md) for the local dev loop and tests, and
[Troubleshooting](docs/TROUBLESHOOTING.md) when something fails.

## Design documents

- [Implementation status](docs/IMPLEMENTATION_STATUS.md)
- [Development guide](docs/DEVELOPMENT_GUIDE.md)
- [High-level design](docs/HLD.md): architecture, module map, request lifecycle, failure modes,
  requirement gaps
- [Low-level design](docs/LLD.md): interfaces and algorithms for providers, routing, reliability,
  billing, limits, caching and evaluation
- [Provider integration guide](docs/PROVIDER_INTEGRATION.md): adapter contract, error policy, vendor notes, adding a provider
- [Routing engine](docs/ROUTING_ENGINE.md): policies, filters, strategies, explanations
- [Reliability](docs/RELIABILITY.md): retries, circuit breaker, fallback, streaming, idempotency
- [Cost accounting](docs/COST_ACCOUNTING.md): pricing registry, usage records, rate limits, budgets, analytics
- [Evaluation engine](docs/EVALUATION_ENGINE.md): datasets, runs, metrics, LLM-as-a-judge, statistics
- [Prompts and experiments](docs/PROMPTS_AND_EXPERIMENTS.md): versions, labels, rendering, A/B tests, feedback
- [Dashboard](docs/DASHBOARD.md): architecture, sessions, filters, chart conventions, page-to-endpoint map
- [Database design](docs/DATABASE_DESIGN.md): schema, ERD, isolation, transactions, retention
- [API design](docs/API_DESIGN.md): gateway, admin and ops contracts
- [Security](docs/SECURITY.md): threat model, authentication, isolation, retention, audit results
- [Observability](docs/OBSERVABILITY.md): spans, metrics, PromQL, alert rules
- [Testing](docs/TESTING.md): suites, failure tests, how to run
- [Benchmarks](docs/BENCHMARKS.md): method and measured results
- [Deployment](docs/DEPLOYMENT.md): Compose, configuration, production checklist
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Product requirements](docs/PRD.md) and [software requirements](docs/SRS.md)
- [Roadmap](docs/ROADMAP.md)
- [Project summary for resumes and interviews](docs/RESUME_PROJECT.md)
- [Architecture decision records](docs/adr/README.md)

## Stack

| Area | Technologies |
|---|---|
| Backend | Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2 (async), Alembic, HTTPX |
| Data | PostgreSQL 16 + pgvector, Redis 7, FastEmbed (local ONNX embeddings) |
| Frontend | React 19, TypeScript, Vite, Tailwind CSS, Recharts, TanStack Query |
| Observability | OpenTelemetry, Prometheus, structlog |
| Tooling | Docker Compose, GitHub Actions, pytest, Ruff, MyPy |
