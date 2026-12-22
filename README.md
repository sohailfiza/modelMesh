# ModelMesh

An AI gateway and evaluation platform. It provides one OpenAI-compatible API in front of OpenAI,
Anthropic and Google Gemini. Planned capabilities:

- deterministic policy-based routing
- retries, circuit breakers and fallbacks
- token and cost accounting
- distributed rate limits and budgets
- exact and semantic caching
- an offline evaluation and benchmarking engine
- A/B experiments and prompt versioning
- multi-tenancy and OpenTelemetry observability

> **Status: Phase 1 (backend foundation) complete.** It includes auth, organizations, projects,
> API keys, RBAC, the audit log, health checks and structured logging. The gateway and the LLM
> features are not built yet. See
> [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md). Only capabilities marked ✅
> there exist.

## Quick start

```bash
cp .env.example .env
make up            # postgres + redis + migrations + API on http://localhost:8000
docker compose exec -e MODELMESH_ADMIN_PASSWORD='choose-a-long-password' \
    api python -m app.cli create-admin --email you@example.com --org-name "My Org"
curl localhost:8000/ready
```

Create a project and an API key through the admin API (`POST /admin/v1/auth/login`, then
`POST /admin/v1/orgs/{org_id}/projects` and `.../projects/{id}/api-keys`), and call the gateway.
It works without any paid provider key, using the built-in mock models:

```bash
curl localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MODELMESH_KEY" -H 'content-type: application/json' \
  -d '{"model": "mock/echo", "messages": [{"role": "user", "content": "hello"}]}'
```

Set `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `GEMINI_API_KEY` to enable real providers, then
register their models with `POST /admin/v1/models`. Real requests are billed by the vendor.

See the [Development guide](docs/DEVELOPMENT_GUIDE.md) for the local dev loop, tests and
troubleshooting.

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
- [Database design](docs/DATABASE_DESIGN.md): schema, ERD, isolation, transactions, retention
- [API design](docs/API_DESIGN.md): gateway, admin and ops contracts
- [Architecture decision records](docs/adr/README.md)

## Planned stack

| Area | Technologies |
|---|---|
| Backend | Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2 (async), Alembic, HTTPX |
| Data | PostgreSQL 16 + pgvector, Redis |
| Frontend | React, TypeScript, Vite, Tailwind, Recharts |
| Observability | OpenTelemetry, Prometheus, structlog |
| Tooling | Docker Compose, GitHub Actions, pytest, Ruff, MyPy |
