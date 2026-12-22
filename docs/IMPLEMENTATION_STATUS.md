# Implementation Status

_Last updated: 2026-12-22 (end of Phase 9)_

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
| 2: Provider infrastructure | ✅ (details below) |
| 3: Gateway, routing, reliability | ✅ (details below) |
| 4: Usage, cost, rate limits, budgets | ✅ (details below) |
| 5: Caching | ✅ (details below) |
| 6: Evaluation engine and job queue | ✅ (details below) |
| 7: Experiments and prompt management | ✅ (details below) |
| 8: Dashboard | ✅ (details below) |
| 9: Production readiness | ✅ (details below) |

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
| OpenTelemetry (basic) | ✅ | Phase 1 installed the tracer provider and FastAPI instrumentation; completed in Phase 9 (see below). |
| Prometheus metrics (basic) | ✅ | HTTP request count and latency by route template, auth failures, dependency errors; domain metrics added in Phases 3–9. |
| Admin auth | ✅ | argon2id passwords, 15 min HS256 access JWT, rotating refresh tokens (httpOnly SameSite=Strict cookie) with reuse detection that revokes the family, login throttling, password change that revokes sessions |
| Users | ✅ | Platform-admin user creation; signup off by default (`ALLOW_SIGNUP`); CLI `create-admin` |
| Organizations, memberships, RBAC | ✅ | Roles: owner, admin, developer, viewer. Last-owner protection. Only owners manage the owner role. Soft delete. |
| Projects | ✅ | CRUD, cursor pagination, archive. Archived projects' keys stop authenticating. |
| API keys | ✅ | `mm_live_<prefix>_<secret>`, HMAC-SHA256 with pepper, shown once, scopes, expiry, revocation that invalidates the auth cache immediately, Redis auth cache (30 s), throttled `last_used_at` |
| Gateway API-key auth dependency | ✅ | `ApiKeyDep` / `require_scope`. Exercised through a test-only route until `/v1/*` lands in Phase 3. |
| Audit log | ✅ | Written in the same transaction as each admin mutation, with redacted `changes` |
| Tenant isolation | ✅ | Repository scoping. 21 cross-tenant request cases return 404. Metadata test on `organization_id`. |
| Docker image + Compose | ✅ | Non-root image; `migrate` one-shot service; Postgres (pgvector) and Redis. Verified locally: `docker compose up --wait`, `/ready`, admin bootstrap, login. |
| CI (GitHub Actions) | ✅ | Lint, mypy, tests with Postgres and Redis services, image builds. Written in Phase 1; first run on GitHub at the end of Phase 9 (green). |
| Postgres RLS | ✅ | Implemented in Phase 9 (ADR-0010) |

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

## Phase 2: Provider infrastructure

| Item | Status | Notes |
|---|---|---|
| Canonical request/response/stream types | ✅ | `app/providers/schemas.py`. Text and image parts, JSON object and JSON schema response formats. |
| Provider interface + registry (DI) | ✅ | `BaseLLMProvider`. `ProviderRegistry` is built in the lifespan and stored on `app.state.providers`. A provider is enabled only when its key is set. |
| Error normalization + policy table | ✅ | 12 kinds, each with retry / fallback / trips-breaker flags. Messages are redacted and truncated. `possibly_billed` is set on read timeouts. |
| OpenAI adapter | ✅ | Complete, stream (`include_usage`), cached and reasoning tokens, refusal → content filter, error-code mapping, list models. `OpenAICompatibleProvider` is the base for compatible endpoints. |
| Anthropic adapter | ✅ | System merge, role merge, base64 and URL images, cumulative stream usage, in-stream `error` events, 529 → overloaded |
| Gemini adapter | ✅ | `systemInstruction`, `responseJsonSchema`, thought parts excluded, `thoughtsTokenCount` counted as output, `RetryInfo`, per-day quota → `QUOTA_EXCEEDED`, paginated model list |
| Streaming (provider level) | ✅ | In-house SSE parser. Non-2xx responses fail before the first event. A truncated stream raises `CONNECTION`. Gateway SSE to clients comes in Phase 3. |
| Timeouts | ✅ | Per-call `ProviderTimeout`; pooled clients per provider; `follow_redirects=False` |
| Mock provider | ✅ | Deterministic echo/lorem/json, plus fault modifiers for latency, per-token delay, fail rate, error kinds, timeout, invalid response, mid-stream abort and missing usage |
| Provider unit tests | ✅ | 134 tests using `respx` HTTP mocks; no network |
| Live provider tests | 🟡 | `tests/live`, opt-in (`-m live`), skipped without keys. **Never run.** They need paid keys, and none are configured. |
| Tool / function calling | ⏳ | Out of v1 scope (spec §5.2 does not require it) |

### Verification (local, 2026-12-22)

- `pytest`: full suite **256 passed**, 3 live tests deselected. One regression test (empty env vars) was added afterwards, and the unit suite was re-run: **189 passed**. Branch coverage **94 %**. Run time was
  about 80 s on a heavily loaded machine (load average 10–16 from other processes). The suite
  itself is CPU-light.
- `ruff check`, `ruff format --check`, and `mypy --strict` (`app` + `tests`): clean.
- Vendor payloads in tests are written by hand from public API documentation, checked
  2026-12-22. They are not recordings. Real-vendor compatibility stays unverified until the live
  tests are run with keys.

### Bugs found and fixed during Phase 2

- An empty variable in `.env` or Compose, such as `MOCK_PROVIDER_ENABLED=`, crashed settings
  parsing. Settings now use `env_ignore_empty=True`, and a regression test covers it.
- The Phase 0 cost formula (LLD §6.1) would have billed Anthropic cache-write tokens twice. It
  was corrected before any billing code exists.

## Phase 3: Gateway, routing and reliability

| Item | Status | Notes |
|---|---|---|
| `POST /v1/chat/completions` (JSON + SSE) | ✅ | OpenAI-compatible body plus the `modelmesh` extension. Unknown parameters are rejected. Request IDs, `X-ModelMesh-*` headers, error envelope. |
| `GET /v1/models` | ✅ | Filtered by provider configuration and access policy; includes aliases |
| Model registry (providers, models, versioned pricing) | ✅ | Migration `0002`. Admin CRUD. `sync-catalog` seeds the mock models (synthetic prices) and, since Phase 4, sourced real vendor models. |
| Access policies (org + project) | ✅ | Allow and deny lists for providers and models, cross-provider fallback switch, per-request cost cap. Both levels must permit a model. |
| Routing policies (project > org > platform) | ✅ | Aliases, `auto`/`default`, constraints, fallback and retry tuning, client override flag |
| Routing strategies | ✅ | explicit, priority, capability, lowest_cost, lowest_latency, availability, weighted (deterministic). Quality-based routing ⏳ (needs Phase 6 evaluation data). |
| Routing explanations + simulate | ✅ | `X-ModelMesh-Route`, debug decision (needs the `debug` scope), stored decision, `POST /orgs/{id}/routing/simulate` |
| Rolling model stats | ✅ | Redis latency samples and per-minute ok/err; degrades to "unknown" without Redis |
| Retry engine | ✅ | Full-jitter backoff, Retry-After, per-candidate and total caps, deadline-aware |
| Circuit breaker | ✅ | Redis Lua (shared across replicas) with an in-process fallback; half-open probe limit; doubling recovery |
| Fallback | ✅ | Error-kind eligibility, larger-context-only for context errors, cross-provider restriction, recorded per attempt |
| Streaming failover | ✅ | Retry and fallback before the first event; error event after it; heartbeat; deadline; disconnect → `cancelled` |
| Idempotency | ✅ | Replay, 409 in progress, 422 key reuse, release on failure, 503 when Redis is down |
| Request log (`requests`, `request_attempts`) | ✅ | Every request, including routing errors. Tokens, estimated cost, timings, gateway overhead. No prompt or response text. |
| Cost per request | ✅ | Computed from the price in force; usage records, aggregation, recalculation and budgets added in Phase 4 |
| Budget-aware fallback | ✅ | Phase 4 |

### Verification (local, 2026-12-22)

- `pytest`: full suite **355 passed** (3 live tests deselected). Tests added afterwards, each run
  green: real-socket streaming 1, stats 4, CLI sync 1, latency strategy 1. Branch coverage of
  the full run was **94 %**.
- `ruff check`, `ruff format --check`, and `mypy --strict` (`app` + `tests`): clean.
- Migration `0002`: upgrade, `alembic check` (no drift) and downgrade verified on a scratch DB.
- Docker Compose smoke test: `migrate` ran `0002` plus the catalog sync. Through the running stack
  a non-streaming call, a streaming call, `/v1/models` and `/metrics` all behaved as expected.
- **Streaming over a real TCP socket** (httpx/httpcore, with the heartbeat reading from several
  asyncio tasks) is verified by `test_stream_real_socket.py`.
- **Not verified:** the real OpenAI, Anthropic and Gemini APIs (no keys configured), and
  multi-replica behavior beyond the multi-instance breaker tests against one Redis.

### Deviations from the Phase 0 design

| Design said | Implemented | Why |
|---|---|---|
| Exclusion constraint on price windows | Row lock plus partial unique index plus app checks | Avoids the `btree_gist` extension |
| `routing_policies.fallback.on_kinds` | Fallback eligibility fixed in code | Tenants must not enable fallback on client errors |
| `simulate` per policy id | `POST /orgs/{id}/routing/simulate` with a full sample request | Simulates resolution of any model, alias or `auto` |
| Pipeline of step objects | One service with small step methods | Fewer moving parts at this size; collaborators are unit-tested |
| `max_latency` rejects with too few samples (`unverifiable`) | Kept and marked `latency_unverified` | Otherwise new models could never satisfy a latency constraint |

### Bugs found and fixed during Phase 3

- **Redis-outage crash.** New Redis error paths called `mm_dependency_errors_total` without its
  `operation` label. That raised `ValueError` inside the error handler, so a Redis outage would
  have failed gateway requests. The Redis-down integration test caught it.
- **Expired `updated_at`.** `updated_at` was read after commit without a refresh, which caused
  `MissingGreenlet` on model and provider updates.
- **Scheduled prices applied early.** A future `effective_from` would have been used immediately,
  because the catalog loaded the open row. It now loads the price in force.
- **Wrong error for oversized `max_tokens`.** A huge `max_tokens` was reported as
  `context_length_exceeded`. The output-limit check now runs first, giving
  `max_tokens_too_large`.

## Phase 4: Usage, cost, rate limits and budgets

Full description: [COST_ACCOUNTING.md](COST_ACCOUNTING.md).

| Item | Status | Notes |
|---|---|---|
| Real vendor models with sourced prices | ✅ | `gpt-5.4-mini`, `claude-haiku-5-5`, `claude-sonnet-5-6`, `gemini-3.8-flash`. Each price has `source_url` + `as_of` (2026-12-22). Gemini seeds two versions (introductory price, then the announced 2027-01-01 price). Unconfirmed items are recorded in `notes`: the OpenAI cached-input price is charged at the full input price, Haiku's >100K tier is avoided by capping its context at 100K. **Never called live** (no keys). |
| Usage records | ✅ | Migration `0003`. One row per billed call; estimated input-only rows for failed attempts that may have been billed; `pricing_id` on every row; `requests.cost_usd` = sum; written in the request-log transaction |
| Pricing recalculation | ✅ | `POST /admin/v1/pricing/recalculate`. Keeps the first original cost, refreshes request totals, audited. Synchronous, ≤ 500k rows. |
| Rate limits (RPM, TPM, concurrency, daily/monthly tokens) | ✅ | Global / org / project / API key / end-user scopes. One atomic Lua check-then-apply; TPM and token counters corrected at settlement; per-process fallback during a Redis outage |
| Budgets (reserve / adjust / settle / release / expire) | ✅ | Org / project / API key; daily / monthly / total; hard or soft; micro-USD Lua; seeded from Postgres; reaper + reconciliation; fail closed on Redis outage unless `budget_fail_open` |
| Budget-aware fallback | ✅ | Unaffordable candidates are skipped (`skipped_budget`); 402 only when none fits |
| Warning thresholds | ✅ | `X-ModelMesh-Budget-Warning` header; one `budget_alerts` row + audit entry + metric per threshold per period |
| `GET /v1/usage` | ✅ | Project-scoped, `usage:read` scope |
| Admin analytics + request log | ✅ | Overview, usage, cost, latency (percentiles in SQL), request list/detail with cursor pagination; all tenant-scoped |
| Limits and budgets admin API | ✅ | `GET/PUT /orgs/{id}/limits`, `GET/PUT /limits/global`, budget CRUD + live status |
| Budget alert notifications (email/webhook) | ⏳ | Alerts are recorded and exported as metrics only |

### Verification (local, 2026-12-22)

- `pytest`: full suite **412 passed** (3 live tests deselected), branch coverage **94 %**. Two
  tests added afterwards (maintenance loop, `budgets-maintenance` CLI) were run green.
- Concurrency checks against real Redis:
  - 100 concurrent admissions against `rpm=25` admitted exactly 25.
  - 50 concurrent $0.10 reservations against a $1.00 budget admitted exactly 10.
- `ruff check`, `ruff format --check` and `mypy --strict` (`app` + `tests`): clean.
- Migration `0003`: upgrade, `alembic check` (no drift), downgrade and re-upgrade verified on a
  scratch DB.
- Docker Compose smoke test (rebuilt image):
  - `migrate` ran `0003` and seeded 4 real models / 5 price versions.
  - With a $0.0013 daily budget, two `mock/lorem` calls cost $0.0006006 each and the third
    returned 402.
  - Budget status reported $0.001202 spent from Redis, with the 50 % alert recorded.
  - `/v1/usage`, the analytics overview and the cost and threshold metrics returned persisted
    figures.
- **Not verified:** real provider calls and prices in practice; rate-limiter accuracy at window
  boundaries (the Phase 9 benchmark); behavior with several gateway replicas beyond the shared
  Redis scripts.

### Deviations from the Phase 0 design

| Design said | Implemented | Why |
|---|---|---|
| `tiktoken` for OpenAI token estimates | `chars / 4` heuristic for all providers | Estimates only bound reservations; settlement uses provider usage |
| Pricing refresh via Redis pub/sub | Catalog TTL cache (10 s) + local invalidation | Simpler; bounded staleness across replicas |
| `limit_policies` unique on `(scope_type, scope_id)` | `(organization_id, scope_type, scope_id)` + shape CHECK | Per-end-user default rows of different orgs both have a NULL `scope_id` |
| Budget reservation made before execution | Made by an executor hook before each candidate | Enables budget-aware fallback to a cheaper candidate |
| Reaper / reconcile as worker jobs | asyncio loop in the API process + CLI command | The job queue arrives in Phase 6 (since Phase 6 they also run as worker jobs; see below) |
| Recalculation returns a job id | Synchronous with a row cap | No job queue yet |

### Problems found and fixed during Phase 4

- **Reservation timing.** Settling inside the streaming generator could be cut short by a client
  disconnect. Settlement is now idempotent and completes in the shielded `finally` path. Its
  "done" flag is set last.
- **Test transport buffering.** httpx's ASGI transport buffers streamed responses, so a
  concurrency test that held a stream open never overlapped. The test now uses concurrent slow
  requests. Real-socket streaming is covered separately.

## Phase 5: Caching

Design and behavior: [LLD §8](LLD.md#8-caching), [ADR-0009](adr/0009-semantic-cache.md).

| Item | Status | Notes |
|---|---|---|
| Exact cache (Redis) | ✅ | Key covers messages and every generation parameter; namespace covers org, project, requested model, routing policy id + version, strategy and org/project generations. Deterministic requests only by default (`temperature 0` or `seed`). |
| Semantic cache (pgvector) | ✅ | Migration `0004` (`vector` extension, HNSW cosine index). Only the final user message is compared; everything else must match exactly. Default threshold 0.95. |
| Embedding abstraction | 🟡 | `FastEmbedProvider` (default, `BAAI/bge-small-en-v1.5`, local, loaded in the background at startup) and `HashEmbeddingProvider` (tests). OpenAI/Gemini embeddings ⏳. |
| Hit safety | ✅ | A hit is served only if the producing model is still a routing candidate. Semantic matching is off for sampled, `json_schema`, image or non-user-final requests and with `exact_output_required`. |
| Streaming | ✅ | Misses are stored after the stream completes; hits are replayed as SSE. |
| Accounting | ✅ | Hits: no attempt, no usage row, cost 0, `cache_result` + `cache_similarity` on the request. Rate limits apply to hits; budgets do not (nothing is reserved). |
| Configuration | ✅ | Platform → org `settings.cache` → project `settings.cache` → request `modelmesh.cache`; validated on write. Per-model opt-out via `models.metadata.cache_enabled = false`. |
| Invalidation | ✅ | `POST /orgs/{id}/cache/purge` (organization / project / model; Admin; audited). Generation bump for exact entries, row deletion for semantic. Expired semantic rows deleted by the maintenance loop. |
| Degradation | ✅ | Redis down → `bypass`; embedder loading or failed → exact layer only; store failures logged and counted, never raised. `/ready` reports the embedder state without failing. |
| Metrics | ✅ | `mm_cache_requests_total{layer,result}`, `mm_cache_similarity`, `mm_cache_semantic_rows_expired_total`; analytics `cache_hit_rate` from persisted rows. |

### Verification (local, 2026-12-22)

- `pytest`: full suite **454 passed** (11 opt-in tests deselected: 3 live-provider, 8
  embedding), branch coverage **94 %**. New: 21 unit tests (keys, eligibility, settings, test
  embedder) and 19 integration tests (exact and semantic hits, streaming replay, tenant and
  project isolation, model opt-out, rate limits on hits, budgets skipped on hits, hit-rate
  analytics, threshold, `exact_output_required`, embedder unavailable, expiry, purge scopes and
  RBAC, settings validation, Redis down → bypass).
- Opt-in `pytest -m embeddings` with the real model: 8 passed. On those 10 hand-picked pairs,
  paraphrases scored 0.953–0.985, same-template questions with a different entity or number
  0.779–0.856, unrelated pairs about 0.40; one embedding took about 4 ms on the development
  machine's CPU. This is a sanity check for the default threshold, not a measure of cache
  accuracy.
- `ruff check`, `ruff format --check` and `mypy --strict` (`app` + `tests`): clean.
- Migration `0004`: upgrade, `alembic check` (no drift), downgrade and re-upgrade on a scratch DB.
- Docker Compose smoke test (rebuilt image, real FastEmbed model):
  - `migrate` ran `0004`; the model downloaded into the `embeddings` volume on first start and
    was ready about 2 s after a restart.
  - With the org in semantic mode: miss → exact hit (cost 0) → paraphrase served as a semantic
    hit at similarity 0.968; "Convert 10 miles…" and "Convert 20 miles…" were both misses.
  - A streaming request was replayed from the cache; a project purge deleted 3 semantic rows and
    the next request missed; metrics and the analytics hit rate matched the requests made.
- **Not verified:** hit rates and lookup latency on realistic traffic (Phase 9 benchmark), HNSW
  behavior at large row counts, semantic accuracy beyond the small probe.

### Deviations from the Phase 0 design

| Design said | Implemented | Why |
|---|---|---|
| Namespace by `provider/model` and one org generation | Requested model + routing policy id/version + strategy + org and project generations | A cached answer must not outlive a routing change; project purges in O(1) |
| Cache lookup before admission | Rate limits before the lookup, budget after it | Hits still count against RPM and concurrency; a hit reserves no budget |
| Embedder "disabled until loaded" in `/ready` | `checks.semantic_cache.embedder` = `not_loaded` / `loading` / `ready` / `error` | More useful to operators; never fails readiness |
| OpenAI/Gemini embedding providers | Not implemented | The local model covers the no-paid-keys requirement; providers can be added behind the protocol |

### Problems found and fixed during Phase 5

- **Cache hits were logged with `cost_usd = NULL`.** Settlement recomputed the cost from usage
  rows (none on a hit) and overwrote the known 0. Found by the integration test; settlement now
  keeps a hit's cost.
- **`budget_fail_open` could not be set through the API.** Phase 4 read the setting, but the
  organization settings allow-list did not include it. It is now accepted and validated as a
  boolean, alongside `cache`.
- **Embedding model failed to download in the container.** The image's home directory is not
  writable by the app user and the Hugging Face client writes its state there. `HF_HOME` and
  `XDG_CACHE_HOME` now point at the `embeddings` volume.

## Phase 6: Evaluation engine and job queue

Design and behavior: [EVALUATION_ENGINE.md](EVALUATION_ENGINE.md), [LLD §12–13](LLD.md#12-evaluation-engine),
[ADR-0008](adr/0008-postgres-job-queue.md).

| Item | Status | Notes |
|---|---|---|
| Datasets and versions | ✅ | Migration `0005`. Versions and cases are immutable: a DB trigger rejects updates, and a version identical to the latest is refused (content hash). Up to 10,000 cases per version; JSON body (no JSONL upload yet). |
| Runs and targets | ✅ | Targets are a model ref, bare name or policy alias plus generation params. Targets and the judge model are dry-routed when the run is created. Prompt targets added in Phase 7. |
| Execution | ✅ | Worker job `evaluation.run`. Missing pairs run with `concurrency` coroutines through `ChatCompletionService` (`source = evaluation`): routing, retries, fallback, budgets and accounting apply; rate limits and cache do not. Resume after a crash relies on the unique pair key. |
| Stopping | ✅ | Cancellation (queued: immediate; running: within about 2 s), `max_cost_usd` (target plus judge spend), hard budget refusal. Partial results are kept and the report is marked incomplete. |
| Metrics | ✅ | exact_match, contains, regex_match, json_valid, json_schema, numeric_tolerance, semantic_similarity (local embeddings), llm_judge; plus latency, tokens, cost and failure rate per target. `task-specific` scoring is covered by regex, JSON Schema and judge rubrics; there is no plug-in loading from user code. |
| LLM-as-a-judge | ✅ | Rubric with 1–5 anchors, JSON verdict, injection-escaped prompt `judge-v1`, rubric hash, judge model, provider and cost stored per result; limitation flags for self-preference, no reference and parse failures. |
| Statistics and report | ✅ | numpy: bootstrap CIs, Wilson interval, exact McNemar, paired bootstrap; `insufficient_data` under 30 pairs; no multiple-comparison correction (flagged). |
| Job queue and worker | ✅ | Postgres `SKIP LOCKED`, leases with heartbeat, retries with backoff, `max_attempts`, dedupe of active jobs, graceful shutdown, metrics on port 9101. |
| Recurring maintenance | ✅ | `budget.reap`, `budget.reconcile`, `cache.purge_expired` as recurring jobs. `retention.purge` ✅ (Phase 9). |
| Quality-based routing from eval scores | ⏳ | Eval data now exists; wiring it into routing is not done. |

### Verification (local, 2026-12-22)

- `pytest`: full suite **498 passed** (11 opt-in tests deselected), branch coverage **94 %**.
  `app/workers/runtime.py` (process startup and signal handling) is at 38 %: it is exercised by
  the Compose smoke test, not by pytest. New: 25 unit tests (metrics, judge
  prompt and parsing, statistics, report) and 19 integration tests: 8 for the job queue (claim
  concurrency, lease expiry, retries and exhaustion, dedupe, lost-lease cancellation, recurring
  scheduling) and 11 for evaluation (immutability trigger, case validation, end-to-end with judge
  and repetitions, a 35-case comparison with a verdict, validation errors, crash resume,
  cancellation, cost cap, budget stop, failing target, tenant isolation and RBAC).
- `ruff check`, `ruff format --check`, `mypy --strict` (`app` + `tests`): clean.
- Migration `0005`: upgrade, `alembic check` (no drift), downgrade to `0004` and re-upgrade on a
  scratch DB.
- Docker Compose smoke test (new `worker` service): a 40-case dataset run against `mock/echo` and
  `mock/lorem` with exact match, semantic similarity and the mock judge finished 80 pairs in about
  1.6 s for $0.0012095 of mock-priced spend. Echo scored 1.0 / 1.0 / 5.0, lorem 0.0 / 0.541 / 1.0.
  All three comparisons were `a_better` (exact match McNemar p ≈ 1.8e-12; similarity difference
  0.4585, CI [0.4548, 0.4618]). Limitations reported: model_graded, multiple_comparisons,
  self_preference_risk. Worker metrics showed the recurring jobs succeeding.
- These numbers come from mock providers and say nothing about real model quality.
- **Not verified:** long runs against real providers, throughput with many workers, very large
  datasets (10,000 cases × several targets).

### Deviations from the Phase 0 design

| Design said | Implemented | Why |
|---|---|---|
| A single scheduler elected with an advisory lock | Every worker enqueues recurring jobs; the dedupe index and a "finished within interval" check keep it to one per interval | No held connection or leader failover to get right |
| Targets may name a `routing_policy_id` | Targets name a model ref or a policy alias in `model` | One field, resolved by the same router as the gateway |
| Dataset upload as JSONL | JSON array of cases | Simpler and validated by the same schema; JSONL import ⏳ |
| Reaper and reconcile in the API process | Also worker jobs; the Compose `api` sets `MAINTENANCE_ENABLED=false` | The loop stays for deployments without a worker |

### Problems found and fixed during Phase 6

- **The first worker design cancelled the caller on a lost lease.** The heartbeat cancelled the
  task running `run_once`, which in tests was the test itself. Each handler now runs in its own
  task, which is the one cancelled.
- **Adding the `mock/judge` model broke the mock provider's model-list test.** The expected list
  was updated.

## Phase 7: Prompts, experiments and feedback

Design and behavior: [PROMPTS_AND_EXPERIMENTS.md](PROMPTS_AND_EXPERIMENTS.md),
[LLD §9–11](LLD.md#10-prompts).

| Item | Status | Notes |
|---|---|---|
| Prompt templates and versions | ✅ | Migration `0006`. `{{ name }}` placeholders only, JSON Schema variables with defaults, validation when written. Drafts editable; published versions immutable (DB trigger); archive. |
| Labels, release and rollback | ✅ | Labels point at published versions; moves audited with from/to version. Applied immediately in the process that moved them; elsewhere within 5 s. |
| Gateway rendering (`modelmesh.prompt`) | ✅ | Rendered messages first, request messages appended; default model and params; published versions only; version id on the request row, in the response and in the cache namespace. |
| Prompt testing | ✅ | `POST .../versions/{v}/test` runs once through the gateway service (`source = prompt_test`), drafts included. |
| Prompt evaluation | ✅ | Evaluation targets with a `prompt` render case `variables`; labels pinned when the run is created. |
| Experiments | ✅ | Match on model and/or prompt; variants change model and/or prompt version; deterministic hash bucketing per request, end user or API key; assignments recorded with the request; one running experiment per match; start/pause/complete; auto-complete at `ends_at` (worker job). Enrolled requests bypass the cache. |
| Experiment analysis | ✅ | Error rate (two-proportion z-test), latency, cost, feedback (bootstrap CI of the difference); min samples per variant; Bonferroni for several challengers; winner only on the primary metric; interim results flagged. |
| Feedback (`POST /v1/feedback`) | ✅ | Score 0–1 and/or label per request, last write wins, project-scoped. |
| Routing-policy variants | 🟡 | A variant routes to a policy by naming its alias as `model`; there is no separate `routing_policy_id` field. |
| Sequential testing, automatic winner promotion | ⏳ | Not planned for v1; interim results are flagged instead. |

### Verification (local, 2026-12-22)

- `pytest`: full suite **534 passed** (11 opt-in tests deselected), branch coverage **94 %**.
  `app/prompts` 92–93 %, `app/experiments` 91–99 %.
- New tests:
  - 17 unit tests: rendering, template validation, request schema, prompt defaults, bucketing,
    variant boundaries, units, matching, two-proportion test, mean difference, analysis
    verdicts, experiment schema.
  - 9 prompt integration tests: lifecycle and rollback audit, DB immutability, gateway
    rendering, error codes, label move and cache split, prompt test endpoint, isolation,
    evaluation with prompt targets, listing and labels.
  - 9 experiment integration tests: assignment and recording, sticky end-user assignment,
    lifecycle and conflicts, failing variant losing on error rate, feedback, prompt-version
    variants, worker auto-complete, isolation and RBAC, draft edits.
  - 1 concurrency test for dataset versions.
- `ruff check`, `ruff format --check`, `mypy --strict` (`app` + `tests`): clean.
- Migration `0006`: upgrade, `alembic check` (no drift), downgrade to `0005` and re-upgrade on a
  scratch DB. The version foreign keys are confirmed as NO ACTION.
- Docker Compose smoke test (rebuilt images; `migrate` ran `0006`):
  - A prompt with two versions rendered v2, then v1 after a label rollback. The test endpoint
    ran a version in 23 ms.
  - An end-user experiment (`mock/echo` vs `mock/lorem`) over 300 requests from 60 users split
    145/155. No user saw two variants.
  - With 80 feedback scores and `min_samples_per_variant` 50:
    - latency: `no_significant_difference` (both mock models answer in about 1 ms);
    - cost: `control_better` (lorem returns more tokens);
    - feedback: `insufficient_data` (41 and 39 scores).
  - The worker ran `experiments.complete_expired`.
- These are mock-provider numbers and say nothing about real models.
- **Not verified:** experiments on real traffic volumes, the analysis query beyond tens of
  thousands of assignments, label propagation timing across several API processes.

### Deviations from the Phase 0 design

| Design said | Implemented | Why |
|---|---|---|
| Pipeline: RenderPrompt → AssignExperiment | ResolvePrompt → AssignExperiment → RenderPrompt | A variant may replace the prompt version, so assignment has to come before rendering |
| `match` as free JSON with one running experiment per `match->>'alias'` | `match_model` and `match_prompt` columns, a canonical `match_key`, and a partial unique index on it | Explicit, validated fields; prompt-based experiments need a second key |
| Variants with `model_ref` or `routing_policy_id` | A single `model` field (model ref, name or policy alias), plus `prompt_version` | Same resolution as gateway requests and evaluation targets |
| Unit without an id assigned anyway | Not enrolled | Random assignment would break per-unit consistency |
| Version FKs with RESTRICT (`evaluation_runs.dataset_version_id` in 0005) | NO ACTION | RESTRICT can fail inside a project or organization cascade delete |

### Problems found and fixed during Phase 7

- **Starting a conflicting experiment returned a 500 instead of 409.** The error message read
  an attribute of the ORM row after the rollback had expired it, which triggered a lazy load
  outside the async context. The value is now read before the commit.
- **Duplicate experiment names returned a 500.** The unique violation surfaced at the `flush`
  before the variants were inserted, outside the `try` around `commit`.
- **The same flush-ordering bug existed in Phase 6 dataset versions.** Two concurrent writers
  of version N+1 produced a 500 instead of 409 `dataset_version_conflict`. A new test sends six
  concurrent writes; four of them collided on each of three runs and all received 409.
- **Patching an experiment's dates would have written JSON strings into datetime columns.**
  Found in code review before the tests ran; fields are now applied as Python values. The
  draft-edit test covers the path.

## Phase 8: Admin dashboard

Design and behavior: [DASHBOARD.md](DASHBOARD.md). Code: `frontend/` (React 19, TypeScript,
Vite 8, Tailwind CSS 4, Recharts 3, TanStack Query, React Router 7).

| Item | Status | Notes |
|---|---|---|
| Sign-in and session | ✅ | Access token in memory only; the HttpOnly refresh cookie restores the session on reload; concurrent 401s share one refresh; an expired session returns to sign-in. |
| Same-origin serving | ✅ | Vite dev proxy and, in the container, nginx proxy `/admin`, `/v1`, `/health`, `/ready` to the API. No CORS needed. `/metrics` is not proxied. CSP, `X-Frame-Options: DENY`, `nosniff`, `no-referrer`. |
| Overview | ✅ | Total, successful and failed requests, average and P95 latency, tokens, estimated spend, cache hit rate, provider availability, model distribution, requests and spend per day. All from `analytics/overview` and `analytics/usage`. |
| Usage and cost analytics | ✅ | Group by day, month, model, provider, project or API key; latency percentiles with TTFT and gateway overhead; spend by model, project and provider; cost per successful request. |
| Filters | ✅ | Date range (presets or custom UTC days), project, provider and model, in one row above the content; kept in the URL and carried across pages. Tenant = the organization picker. |
| Request logs | ✅ | Cursor pagination, status filter, detail with attempts, usage records and the routing decision. |
| Organizations, members, projects, API keys | ✅ | Create, rename, archive; add, re-role and remove members; key creation shows the plaintext key once; revoke. Controls hidden below the role the API requires (the API still enforces it). |
| Providers, model registry, pricing | ✅ | Credential presence (never the credential), enable/disable, model status, price history, new price versions (platform admins). |
| Routing policies | ✅ | Organization and platform policies (JSON editor validated by the API), organization access policy, routing simulation (no provider call). |
| Budgets and rate limits | ✅ | Budget status meters (spent, reserved, remaining) refreshed every 30 s; create, enable/disable and delete budgets; edit organization limits. |
| Evaluation datasets, runs, comparisons | ✅ | Versions and cases (JSONL upload), runs with live progress and cancel, per-case results, comparison report with CIs, paired tests, verdicts, limitations and methodology. |
| Experiments and prompts | ✅ | Experiment lifecycle and results (winner only when the API declares one; interim and sample-size notices shown); prompt versions, publish, label moves (rollback) and test runs. |
| System health | ✅ | New endpoint `GET /admin/v1/system/health`: readiness checks, per-model circuit state and rolling router stats, job-queue counts. Job error text is returned to platform admins only. |
| Settings and audit log | ✅ | Account, password change, organization details; new endpoint `GET /admin/v1/orgs/{org_id}/audit-logs` (admins; action-prefix filter, cursor pagination). |
| Charts | ✅ | Dataviz reference palette (validated: light and dark pass all hard checks; light slots 2–3 are below 3:1 contrast, mitigated by the table view on every chart). One axis, legends only for two or more series, status always icon + label, dark mode re-stepped. |
| Editing org settings (cache policy, logging) in the UI | ⏳ | Shown read-only; changed through the admin API. |
| Creating models and recalculating prices in the UI | ⏳ | Admin API only. |

### Verification (local, 2026-12-22)

- Backend: `pytest` **538 passed** (11 opt-in deselected); 4 new integration tests for system
  health (live breaker and stats, platform-admin-only job errors, authentication) and the audit
  log (filters, LIKE wildcards matched literally, pagination, tenant isolation, viewer 403).
  `ruff check`, `ruff format --check`, `mypy --strict` (`app` + `tests`, 208 files): clean.
- Frontend: `tsc -b` clean, `oxlint` clean, **29 Vitest tests** passing:
  - unit tests for formatting (missing values render as a dash, never 0), filters and
    windows, JSONL parsing, template placeholders, and the API client (bearer token, single
    shared refresh on concurrent 401s, session expiry, structured and validation errors);
  - page tests against a mocked API: sign-in and failed sign-in, overview figures and the
    filter window, chart table view, API key shown once, viewer gating, experiment with
    insufficient data (no winner), system health wording, routes clear of proxied paths.
  - The viewer-gating test was checked by removing the role check: it failed, then passed
    again once restored.
  - Frontend line coverage is not measured.
- Production build: largest chunks 446 kB (Recharts, loaded only on chart pages) and 316 kB
  (app shell), both gzip-compressed to about 125 kB and 100 kB.
- Docker Compose: the `dashboard` service built and became healthy on port 3000. Through nginx:
  login set the refresh cookie (`HttpOnly`, `SameSite=Strict`, path `/admin/v1/auth`),
  refresh by cookie worked, deep links served the app shell, `/metrics` was not proxied.
- Headless Chromium (Playwright) against the Compose stack with a seeded demo organization
  (mock providers only: 420 gateway requests, a 36-case evaluation run, a prompt with two
  versions, a running experiment): all 18 pages loaded with no console errors and no failed
  admin calls (apart from the expected 401 of the pre-login session check). Light and dark
  screenshots were reviewed by eye; the dark experiment modal and evaluation pages were
  exercised interactively.
- **Not verified:** browsers other than Chromium, screen readers, narrow (mobile) layouts,
  very large organizations (thousands of projects or budgets on one page).

### Problems found and fixed during Phase 8

- **The `/health` dashboard route collided with the API liveness path.** A full page load of
  `/health` was proxied to the backend and showed `{"status": "ok"}`. The page moved to
  `/system-health`; a test now checks that no dashboard route uses a proxied prefix.
- **Filter selects ignored their width.** A base `w-full` class won over the caller's width;
  fields now take full width only when no width is given.
- **Sub-millisecond latencies read "0 ms" and tiny p-values "0.0000".** Values under 10 ms show
  one decimal; p-values below 0.0001 show `<0.0001`.
- **The cache hit rate showed "no lookups" for the first seeded traffic.** Not a dashboard bug:
  those requests used the provider default temperature, and sampled outputs are deliberately not
  cached (LLD §7). Repeated `temperature: 0` requests then showed 44 exact hits of 50 lookups.

## Phase 9: Production readiness

Docs: [OBSERVABILITY.md](OBSERVABILITY.md), [SECURITY.md](SECURITY.md), [TESTING.md](TESTING.md),
[BENCHMARKS.md](BENCHMARKS.md), [DEPLOYMENT.md](DEPLOYMENT.md),
[TROUBLESHOOTING.md](TROUBLESHOOTING.md), [ROADMAP.md](ROADMAP.md), [PRD.md](PRD.md),
[SRS.md](SRS.md), [RESUME_PROJECT.md](RESUME_PROJECT.md).

| Item | Status | Notes |
|---|---|---|
| Tracing: database, Redis, provider HTTP, custom gateway spans, worker jobs | ✅ | `EngineTracer` per engine; Redis args sanitized; no headers or bodies; spans `modelmesh.route`, `.rate_limit`, `.cache.lookup`, `.budget.open`, `.provider.attempt`, `.job` |
| Span privacy | ✅ | Test: a canary prompt and API key appear in no exported span |
| Trace sampling | ✅ | Standard `OTEL_TRACES_SAMPLER(_ARG)`, passed through Compose |
| Prometheus alert rules | ✅ | 8 rules in `infra/prometheus/alerts.yml`; thresholds untuned |
| Compose `observability` profile | ✅ | Jaeger 2.23 and Prometheus 3.17; no collector, Grafana or Alertmanager |
| Postgres row-level security | ✅ | Migration `0008`; 25 tenant tables plus shared-table policies; transaction-local role and org setting; `/ready` checks the role. Worker and platform-admin paths not scoped (ADR-0010) |
| Opt-in payload logging | ✅ | Per org or project; redacted, truncated, expiring; developer role to read; expired payloads hidden before purge |
| Retention purge | ✅ | Hourly worker job: payloads by expiry, requests and audit logs per org settings (off unless set); audited and metered |
| Database outage handling | ✅ | Structured `503 database_unavailable` with `Retry-After`; failed request-log writes counted, response still served |
| Background request-log mode | ✅ (opt-in, off) | Measured: lower c=1 latency, lower throughput under load; kept off |
| Benchmarks | ✅ | `benchmarks/gateway_bench.py`, `benchmarks/analytics_bench.py`; results in BENCHMARKS.md |
| Security review | ✅ | See below |
| Dependency audit | ✅ | `pip-audit`: 8 `orjson` advisories without a fix → `orjson` removed; 1 `pillow` advisory (via `fastembed`, image decoding not used, no fix released) accepted and documented. `npm audit`: 0. Both run in CI (`audit` job) on every push and weekly. |
| CI | ✅ | GitHub Actions, first run green on 2026-12-22 ([run](https://github.com/sohailfiza/modelMesh/actions/runs/51012026196)): backend lint, mypy and tests with Postgres and Redis; dashboard checks and build; both images |
| Redis dead-letter buffer for request-log writes | ⏳ | Designed in Phase 0, not implemented; rows are lost on write failure (documented, alerted) |

### Security review findings (fixed)

- **Client IP spoofing.** uvicorn ran with `--forwarded-allow-ips "*"`, which takes the
  left-most (client-supplied) `X-Forwarded-For` entry, and the application's own fallback did
  the same. A client could rotate its apparent IP to bypass the per-(email, IP) login throttle
  and forge audit-log IPs. uvicorn now runs with `--no-proxy-headers`; with
  `TRUST_PROXY_HEADERS=true` the application uses the entry `TRUSTED_PROXY_HOPS` from the right.
  Unit tests fail against the old logic.
- **Vulnerable dependency.** `orjson` 3.13.0 (latest) has 8 advisories, including out-of-bounds
  writes in `dumps`, which was used on log records containing client strings. Replaced by the
  standard library in its three uses.
- **Expired payloads readable until purge.** Up to an hour after expiry; now filtered.
- **CI type check would fail on a clean install** because `fastembed` (optional extra) was not
  installed; a mypy override for the optional module fixes it.

### Verification (local, 2026-12-22)

- Backend: `pytest` **566 passed** (348 unit, 218 integration; 11 opt-in deselected) in 107 s
  against the Compose Postgres 16 and Redis 7.4. `ruff check`, `ruff format --check` and
  `mypy --strict` (216 files): clean. `mypy` also passes without the optional `semantic` extra
  installed, as in CI.
- New tests this phase include: connected traces with database and Redis spans and no prompt
  text or key in any span (4); payload logging, redaction, role gating, expiry and retention (9);
  row-level security (5); database outage and request-log failure handling (3); client-IP
  handling (7).
- Mutation checks: adding `end_user` to span attributes broke the privacy test; turning RLS off
  made the control query leak; reverting the client-IP fix failed 3 of the 7 new tests.
- Dashboard: `tsc`, `oxlint` and **29 Vitest tests** pass. One run of twelve had a single
  failure in `pages.test.tsx` that did not recur in 11 further runs, including 3 under CPU load;
  it is not diagnosed (most likely a timing-sensitive wait).
- Docker Compose (images rebuilt): all services healthy; `/ready` reports database,
  migrations, `tenant_rls`, Redis, providers and semantic cache `ok`; `orjson` absent from the
  image; uvicorn runs with `--no-proxy-headers`. A login through nginx with a forged
  `X-Forwarded-For: 6.6.6.6` was attributed to the nginx container address. The
  `X-ModelMesh-Request-ID` header, the response body `request_id` and the request-log row id were
  identical; a client `X-Request-ID` was echoed and stored. A revoked key was rejected at once
  (`401 api_key_revoked`).
- Tracing against Jaeger 2.23 and scraping by Prometheus 3.17 with all 8 rules loaded were
  checked earlier in the phase.
- Benchmarks: see [Verified benchmarks](#verified-benchmarks).
- CI on GitHub (pushed 2026-12-22): all four jobs passed on the first run. A clean clone
  installed as in CI (no `semantic` extra) also passed locally: 566 tests, 94 % branch coverage.
- **Not verified:** live provider APIs, Alertmanager delivery, multiple API
  replicas, any deployment beyond one laptop.
- During this phase Docker Desktop's engine stopped once mid-run; the integration tests then
  hung on connection timeouts until it was restarted (now in TROUBLESHOOTING.md).

### Deviations from the Phase 0 design

| Design said | Implemented | Why |
|---|---|---|
| Postgres outage: request records to a Redis dead-letter stream, replayed by the worker | Write failures counted and alerted; row lost | Not built in time; on the roadmap |
| Payload logging modes `none`, `metadata`, `full` per project | Metadata always; bodies opt-in (`payload_logging.enabled`) per org or project | Same effect with one switch |
| Audit log kept 365 days, requests 400 days by default | Kept indefinitely unless the organization sets retention | Silent deletion of billing and audit history is the riskier default |
| Compose observability: OTel collector, Jaeger, Prometheus, Grafana | Jaeger (direct OTLP) and Prometheus | Fewer moving parts for local use |
| Two Redis calls per request | About 8 round trips | Consolidation on the roadmap; measured at ~15 % of API CPU |

### Problems found and fixed during Phase 9

- The global SQLAlchemy instrumentor instruments only the first engine it sees; switched to one
  `EngineTracer` per engine.
- Jaeger v2 has no `/api/traces`; checks use `/api/v3/traces`.
- A first background-logging A/B test was invalid because the variable was not passed into the
  container; Compose now passes it, and the test was repeated.
- Profiling under `uv run` attached to the wrong process; profiles were taken against the
  uvicorn process directly.

## Capability matrix (all phases)

| Capability (spec §) | Status | Target phase |
|---|---|---|
| Foundation, auth, tenancy, RBAC, API keys (5.11, 8) | ✅ | 1 |
| Provider interface + canonical schemas (5.2) | ✅ | 2 |
| OpenAI / Anthropic / Gemini adapters (5.2) | ✅ (mock-tested; live untested) | 2 |
| Mock provider with fault injection | ✅ | 2 |
| Streaming (SSE) | ✅ | 2–3 |
| Tool/function calling | ⏳ | after 3 |
| `POST /v1/chat/completions`, `GET /v1/models` (5.1) | ✅ | 3 |
| Model registry + routing policies and strategies (5.3) | ✅ | 3 |
| Quality-based routing (backed by eval scores) | ⏳ | after 7 |
| Retry, circuit breaker, fallback, idempotency (5.4) | ✅ | 3 |
| Pricing registry, cost calculation, recalculation (5.5) | ✅ | 3–4 |
| Usage records + `GET /v1/usage` + analytics (5.5) | ✅ | 4 |
| Redis rate limiting and budget reservations (5.6) | ✅ | 4 |
| Exact + semantic cache (5.7) | ✅ (local embeddings; provider embeddings ⏳) | 5 |
| Evaluation engine + LLM-as-a-judge (5.8) | ✅ | 6 |
| Postgres job queue + worker (ADR-0008) | ✅ | 6 |
| Experiments, prompt management, feedback (5.9, 5.10) | ✅ | 7 |
| Dashboard (7) | ✅ | 8 |
| Full OpenTelemetry, metrics, alert rules, load and failure tests (9, 10) | ✅ | 9 |
| Postgres RLS | ✅ | 9 |
| Opt-in payload logging and retention (8) | ✅ | 9 |
| CI on GitHub | ✅ | 9 |
| BYOK credentials, `/v1/embeddings`, extra providers | ⏳ | post-v1 |

## Verified benchmarks

One laptop (i5-11400H, 8 GB, WSL2, Docker Desktop), one API process, mock providers, client on the
same host, 2026-12-22. Full method and caveats: [BENCHMARKS.md](BENCHMARKS.md).

| Measurement | Result |
|---|---|
| Gateway overhead, 1 client | client p50 10.0 ms, p95 15.1 ms; server-recorded overhead p50 1 ms |
| Throughput, one process | 88 req/s (1 client), 122 req/s (16), 109 req/s (64) |
| Streaming TTFT, 32 clients, provider first token at 300 ms | p50 317 ms, p95 444 ms |
| Rate-limit accuracy, 100 RPM, 300-request burst | exactly 100 admitted, 200 rejected |
| Concurrency limit 5, 40 slow requests | 10 admitted, 30 rejected, peak 5 in flight |
| Analytics, 1M rows (166k in the window) | overview 244 ms median; request-log page 2.2 ms |
