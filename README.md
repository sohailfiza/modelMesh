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

> **Status: Phase 0 (architecture) complete. No application code yet.**
> See [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md) for what is implemented.
> Only capabilities marked ✅ there exist.

## Design documents

- [High-level design](docs/HLD.md): architecture, module map, request lifecycle, failure modes,
  requirement gaps
- [Low-level design](docs/LLD.md): interfaces and algorithms for providers, routing, reliability,
  billing, limits, caching and evaluation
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
