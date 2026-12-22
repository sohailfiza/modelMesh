# Architecture Decision Records

Format: Context → Decision → Consequences → Alternatives considered. Status values: Proposed,
Accepted, Superseded. All ADRs below were **accepted** at the Phase 0 architecture review (2026-12-22).

| # | Title |
|---|---|
| [0001](0001-modular-monolith.md) | Modular monolith with api and worker processes |
| [0002](0002-httpx-provider-adapters.md) | Provider adapters on raw HTTPX instead of vendor SDKs |
| [0003](0003-openai-compatible-api.md) | OpenAI-compatible API with a `modelmesh` extension object |
| [0004](0004-redis-hot-state.md) | Redis for hot state, Postgres as source of truth |
| [0005](0005-budget-reservations.md) | Budget reservation, settlement and release protocol |
| [0006](0006-deterministic-routing.md) | Deterministic, pluggable routing strategies |
| [0007](0007-api-key-format-and-hashing.md) | API key format and HMAC-SHA256 hashing |
| [0008](0008-postgres-job-queue.md) | Postgres `SKIP LOCKED` job queue for background work |
| [0009](0009-semantic-cache.md) | Semantic cache: pgvector + local embeddings, final-turn matching |
| [0010](0010-tenant-isolation.md) | Application-level tenant scoping, with Postgres RLS as defense in depth (amended Phase 9) |
| [0011](0011-logic-free-prompt-templates.md) | Logic-free prompt templates |
| [0012](0012-observability-stack.md) | OTel traces, prometheus_client metrics, structlog JSON logs |
