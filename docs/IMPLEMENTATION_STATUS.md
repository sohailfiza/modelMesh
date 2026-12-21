# Implementation Status

_Last updated: 2026-12-22 (end of Phase 1)_

Legend:
- ✅ implemented and tested
- 🟡 partial
- 📐 designed, not implemented
- ⏳ planned (not yet designed in detail)

## Phase summary

| Phase | Status |
|---|---|
| 0: Architecture and design docs | ✅ approved 2026-12-22 |
| 1: Backend foundation | ✅ (details below) |
| 2: Provider infrastructure | next |
| 3–9 | 📐 |

## Phase 1: Backend foundation

| Item | Status | Notes |
|---|---|---|
| FastAPI app factory, settings, lifespan | ✅ | `app/main.py`, `app/core/settings.py`. The prod validator rejects default or short secrets. |
| PostgreSQL + async SQLAlchemy 2 | ✅ | asyncpg; pool settings from env |
| Alembic | ✅ | Migration `0001`. A test enforces that models and migrations match and that downgrade and upgrade both work. |
| Redis client | ✅ | Prefixed keys (`REDIS_KEY_PREFIX`) |
| `/health`, `/ready`, `/metrics` | ✅ | Ready checks the DB, the migration head and Redis. Redis down → `degraded` (200); DB down → 503 |
| Structured JSON logging | ✅ | structlog; includes `request_id`, `trace_id` and `span_id`; secret redaction by key and by value pattern |
| Request IDs, body-size limit | ✅ | Pure-ASGI middleware. A client `X-Request-ID` is echoed only if it is safe. |
| OpenTelemetry (basic) | 🟡 | A tracer provider and FastAPI instrumentation are installed. OTLP export happens only if an endpoint is configured. DB, Redis and HTTPX spans come in Phase 9. Export to a real collector has **not** been tested. |
| Prometheus metrics (basic) | 🟡 | HTTP request count and latency by route template, auth failures, dependency errors. Domain metrics come in later phases. |
| Admin auth | ✅ | argon2id passwords, 15 min HS256 access JWT, rotating refresh tokens (httpOnly SameSite=Strict cookie) with reuse detection that revokes the family, login throttling, password change that revokes sessions |
| Users | ✅ | Platform-admin user creation; signup off by default (`ALLOW_SIGNUP`); CLI `create-admin` |
| Organizations, memberships, RBAC | ✅ | Roles: owner, admin, developer, viewer. Last-owner protection. Only owners manage the owner role. Soft delete. |
| Projects | ✅ | CRUD, cursor pagination, archive. Archived projects' keys stop authenticating. |
| API keys | ✅ | `mm_live_<prefix>_<secret>`, HMAC-SHA256 with pepper, shown once, scopes, expiry, revocation that invalidates the auth cache immediately, Redis auth cache (30 s), throttled `last_used_at` |
| Gateway API-key auth dependency | ✅ | `ApiKeyDep` / `require_scope`. Exercised through a test-only route until `/v1/*` lands in Phase 3. |
| Audit log | ✅ | Written in the same transaction as each admin mutation, with redacted `changes` |
| Tenant isolation | ✅ | Repository scoping. 21 cross-tenant request cases return 404. Metadata test on `organization_id`. |
| Docker image + Compose | ✅ | Non-root image; `migrate` one-shot service; Postgres (pgvector) and Redis. Verified locally: `docker compose up --wait`, `/ready`, admin bootstrap, login. |
| CI (GitHub Actions) | 🟡 | Lint, mypy, tests with Postgres and Redis services, image build. Validated with actionlint but **never run on GitHub**, because the repo is local only. |
| Postgres RLS | ⏳ | Phase 9 (ADR-0010) |

### Verification (local, 2026-12-22)

These figures are from local runs, not CI.

- `pytest`: **122 passed** in about 22 s, against the Docker Compose Postgres 16 (pgvector) and
  Redis 7.4.
- Branch coverage: **95 %** overall. `app/cli.py`'s argparse entry point is not covered; its logic
  is tested through `_create_admin`.
- `ruff check`, `ruff format --check`, and `mypy --strict` (`app` + `tests`): clean.
- **Mutation check on tenant isolation.** Removing the `organization_id` filter from
  `ProjectService.get` made the isolation suite fail, as intended. The filter was restored.

### Deviations from the Phase 0 design

| Design said | Implemented | Why |
|---|---|---|
| `citext` for emails and slugs | `varchar` + lowercase CHECK constraints, normalized in the app | No contrib extension needed; same guarantees |
| Session "unit-of-work helper" | Services call `commit()` explicitly (LLD §2.3) | Explicit transaction boundaries, no hidden commit-after-response |
| Compose Redis on 6379 | Host port **6380** (configurable) | Avoids clashing with a locally installed Redis |

### Bugs found and fixed during Phase 1

- An `IntegrityError` was caught wholesale and reported as "slug taken", which hid a foreign-key
  ordering bug. Integrity errors are now mapped only for the expected constraint, and parents are
  flushed before their children.
- The redaction pattern `token` also redacted token *counts* (`input_tokens`, `max_tokens`). The
  pattern now excludes count-style keys, and a regression test covers it.
- Nested FastAPI routers expose only the local route path, so metrics were labeled
  `/auth/login`. The middleware now rebuilds the full route template from path params.

## Capability matrix (all phases)

| Capability (spec §) | Status | Target phase |
|---|---|---|
| Foundation, auth, tenancy, RBAC, API keys (5.11, 8) | ✅ | 1 |
| Provider interface + canonical schemas (5.2) | 📐 | 2 |
| OpenAI / Anthropic / Gemini adapters (5.2) | 📐 | 2 |
| Mock provider with fault injection | 📐 | 2 |
| Streaming (SSE) | 📐 | 2–3 |
| Tool/function calling | ⏳ | after 3 |
| `POST /v1/chat/completions`, `GET /v1/models` (5.1) | 📐 | 3 |
| Model registry + routing policies and strategies (5.3) | 📐 | 3 |
| Quality-based routing (backed by eval scores) | 📐 | after 6 |
| Retry, circuit breaker, fallback, idempotency (5.4) | 📐 | 3 |
| Pricing registry, cost calculation, recalculation (5.5) | 📐 | 4 |
| Usage records + `GET /v1/usage` (5.5) | 📐 | 4 |
| Redis rate limiting and budget reservations (5.6) | 📐 | 4 |
| Exact + semantic cache (5.7) | 📐 | 5 |
| Evaluation engine + LLM-as-a-judge (5.8) | 📐 | 6 |
| Experiments, prompt management, feedback (5.9, 5.10) | 📐 | 7 |
| Dashboard (7) | 📐 | 8 |
| Full OpenTelemetry, metrics, load and failure tests (9, 10) | 📐 | 9 |
| Postgres RLS | ⏳ | 9 |
| BYOK credentials, `/v1/embeddings`, extra providers | ⏳ | post-v1 |

## Verified benchmarks

None yet. Benchmarks are produced in Phase 9 with reproducible scripts. Nothing goes here until it
has been measured.
