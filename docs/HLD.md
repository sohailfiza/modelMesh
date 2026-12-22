# ModelMesh — High-Level Design

> Status: **approved design; implementation in progress**. See
> [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md) for what exists today.

## 1. Purpose

ModelMesh is an AI gateway and evaluation platform. It sits between client applications and LLM
providers (OpenAI, Anthropic, Google Gemini first) and adds:

- one OpenAI-compatible API,
- routing driven by deterministic policies,
- retries, circuit breakers and fallbacks,
- token and cost accounting,
- rate limits and budgets,
- exact and semantic caching,
- an offline evaluation and benchmarking engine,
- A/B experiments and prompt versioning,
- isolation between tenants,
- observability.

## 2. Architectural style

The system is a **modular monolith** ([ADR-0001](adr/0001-modular-monolith.md)): it ships as one
deployable backend image and runs as two process types.

| Process | Entry point | Responsibility |
|---|---|---|
| `api` | `uvicorn app.main:app` | Gateway API (`/v1/*`), Admin API (`/admin/v1/*`), health and metrics. Stateless; scales horizontally. |
| `worker` | `python -m app.workers` | Durable background jobs from a Postgres queue: evaluation runs, budget reconciliation, expired-reservation reaping, cache cleanup, data retention. |

The React dashboard is a separate static build. It talks only to the Admin API.

```mermaid
flowchart LR
    subgraph Clients
        APP["Client apps<br/>(OpenAI SDK / HTTP)"]
        DASH["Admin dashboard<br/>(React SPA)"]
    end

    subgraph Edge
        NGINX["Nginx<br/>TLS, body limits,<br/>static SPA"]
    end

    subgraph Backend["ModelMesh backend (one image)"]
        API["api process<br/>FastAPI"]
        WRK["worker process<br/>job runner"]
    end

    subgraph State
        PG[("PostgreSQL 16<br/>+ pgvector<br/>source of truth")]
        RD[("Redis<br/>hot counters, limits,<br/>breakers, exact cache")]
    end

    subgraph Providers
        OAI["OpenAI"]
        ANT["Anthropic"]
        GEM["Google Gemini"]
        MOCK["Mock provider<br/>(CI / demo)"]
    end

    subgraph Observability
        OTEL["OTel Collector"]
        PROM["Prometheus"]
        JAEGER["Jaeger / Tempo"]
    end

    APP -->|"/v1/* + API key"| NGINX
    DASH -->|"/admin/v1/* + JWT"| NGINX
    NGINX --> API
    API --> PG
    API --> RD
    WRK --> PG
    WRK --> RD
    API --> OAI & ANT & GEM & MOCK
    WRK --> OAI & ANT & GEM & MOCK
    API -.traces.-> OTEL
    WRK -.traces.-> OTEL
    OTEL -.-> JAEGER
    PROM -.scrape /metrics.-> API
    PROM -.scrape.-> WRK
```

## 3. Module map

Each module owns its domain models, services and repositories. API routers in `app/api/` are thin:
they parse input, resolve auth context, call one service, and map the result to a response.
Business logic never lives in a router.

```mermaid
flowchart TB
    subgraph api["app/api (HTTP adapters)"]
        GW_R["gateway routes"]
        ADM_R["admin routes"]
    end

    GW["gateway<br/>request pipeline"]
    RT["routing"]
    REL["reliability<br/>retry, breaker, fallback"]
    PRV["providers<br/>adapters + registry"]
    USG["usage"]
    BIL["billing<br/>pricing, cost"]
    RL["rate_limiting<br/>limits + budgets"]
    CCH["caching"]
    PRM["prompts"]
    EXP["experiments"]
    EVL["evaluation"]
    TEN["tenants<br/>orgs, projects, keys, RBAC"]
    OBS["observability"]
    DB["database"]
    WK["workers"]

    GW_R --> GW
    ADM_R --> TEN & PRM & EVL & EXP & BIL & RT & USG & CCH
    GW --> TEN & RL & CCH & PRM & EXP & RT & REL & USG
    REL --> PRV
    RT --> PRV
    RT --> BIL
    USG --> BIL
    RL --> BIL
    EVL --> REL & RT
    WK --> EVL & RL & CCH & USG
    GW & RT & REL & PRV & RL & CCH -.-> OBS
    TEN & USG & BIL & PRM & EVL & EXP & RT --> DB
```

Dependency rules:

1. `providers` depends on nothing else in the domain. Adapters receive a canonical request and return
   canonical responses and errors.
2. `gateway` orchestrates the request lifecycle. It owns the order of steps; each step is delegated to
   its own module.
3. `evaluation` reuses `routing`, `reliability` and `providers` through an internal
   `CompletionService`. It does not go through HTTP, and it does not depend on `gateway`.
4. Every module that touches tenant data gets a `TenantContext` and filters by `organization_id` in
   its repository layer ([ADR-0010](adr/0010-tenant-isolation.md)).

## 4. Gateway request lifecycle (non-streaming)

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as Gateway pipeline
    participant A as Auth (tenants)
    participant L as Limits & budgets (Redis)
    participant X as Cache
    participant R as Router
    participant E as Reliability engine
    participant P as Provider adapter
    participant U as Usage / Postgres

    C->>G: POST /v1/chat/completions (API key, X-Request-ID?)
    G->>A: authenticate key (HMAC lookup, Redis-cached 30s)
    A-->>G: TenantContext(org, project, key, scopes)
    G->>G: validate payload, size limit, idempotency check
    G->>G: render prompt template (if prompt ref given)
    G->>G: experiment assignment (if active experiment)
    G->>R: decide(request, tenant policies)
    R-->>G: RoutingDecision(ordered candidates, explanation)
    G->>X: lookup(exact / semantic) for primary candidate
    alt cache hit
        X-->>G: cached response
    else miss
        G->>L: atomically check RPM/TPM/concurrency + reserve budget
        L-->>G: reservation id (or 429 / 402)
        G->>E: execute(decision, request)
        loop attempts across candidates
            E->>E: breaker allows?
            E->>P: complete(request, timeout)
            P-->>E: response or normalized ProviderError
            E->>E: classify → retry same, fallback next, or fail
        end
        E-->>G: result + attempt log
        G->>L: settle reservation with actual cost (or release)
        G->>X: store (if eligible)
    end
    G->>U: persist request, attempts, usage (one transaction)
    G-->>C: OpenAI-shaped response + X-ModelMesh-* headers
```

Streaming uses the same pipeline. Two things differ:

- **First-chunk fallback.** The reliability engine opens the provider stream and waits for the first
  content chunk before it commits to that candidate. A failure before that point can still retry or
  fall back. After the first chunk reaches the client, failures are terminal: an SSE `error` event is
  sent and the stream closes.
- **Settlement and persistence** happen in the stream generator's `finally` block. This means a
  client disconnect still records the tokens consumed so far: the provider-reported count if one
  arrived, otherwise an estimate flagged as such.

## 5. Data ownership

| Data | Store | Why |
|---|---|---|
| Orgs, projects, users, keys, policies, pricing, prompts, datasets, runs, experiments | Postgres | Durable business records |
| Request log, attempts, usage, budget reservations (settled), audit log | Postgres | Accounting source of truth |
| Payloads (prompt/response bodies) | Postgres `request_payloads`, off by default | Privacy-controlled, purgeable separately |
| Semantic cache vectors | Postgres + pgvector | Durable, tenant-filtered ANN ([ADR-0009](adr/0009-semantic-cache.md)) |
| Rate-limit windows, concurrency leases, live budget counters and reservations | Redis | High-frequency atomic ops (Lua) |
| Circuit-breaker state, rolling latency and error stats | Redis | Shared across replicas, ephemeral |
| Exact-match cache, idempotency records, auth cache | Redis with TTL | Ephemeral |
| Background jobs | Postgres `jobs` (SKIP LOCKED) | Durable, no extra broker ([ADR-0008](adr/0008-postgres-job-queue.md)) |

Redis is never the only copy of a business fact. Budget spend in Redis is a cache of
`SUM(usage_records.cost)` that a worker job reconciles periodically
([ADR-0004](adr/0004-redis-hot-state.md)).

## 6. Cross-cutting concerns

### 6.1 Reliability posture

- Provider calls have per-attempt timeouts (connect, read, total) and an overall request deadline.
- Retryable errors are classified centrally from normalized `ProviderError.kind`, never from
  vendor-specific strings outside the adapter.
- Circuit breakers are keyed per `provider:model` deployment, with state in Redis. Each process keeps
  an in-memory fallback so a Redis outage does not disable breaking.
- Fallback never crosses a tenant's access policy, and it re-checks the budget against the fallback
  model's price.

### 6.2 What happens when Redis or Postgres fails

| Dependency down | Gateway behavior (default, configurable) |
|---|---|
| Redis | Rate limits fall back to a per-process limiter (fail-open, logged and counted in metrics). Requests from tenants with a **hard** budget are rejected with `503 budget_unavailable` (fail-closed). The cache is bypassed. Breakers use in-process state. `/ready` reports degraded. |
| Postgres | Requests that need the database (admin operations, authentication of keys not in the 30 s Redis auth cache, routing data not in the in-process caches) fail with a structured `503 database_unavailable` and `Retry-After`. A request that was served but whose request-log write then fails still returns its response; the failure is counted in `mm_request_log_failures_total` and that row is lost. (A Redis dead-letter buffer with replay was designed but is not implemented; see ROADMAP.) `/ready` reports not ready. |
| A provider | The circuit opens, and the router skips that provider for candidates until the probes succeed again. |

### 6.3 Security

- API keys are shown once and stored as an HMAC-SHA256 hash with a server pepper
  ([ADR-0007](adr/0007-api-key-format-and-hashing.md)).
- Provider credentials come from environment or secret files and never leave the backend.
- Request metadata (model, tokens, cost, latency, status, routing decision) is always stored.
  Prompt and response bodies are not, unless payload logging is enabled per organization or
  project; stored bodies are redacted, truncated and expire (default 30 days). Request and
  audit retention are configurable per organization. See [SECURITY.md](SECURITY.md).
- Structured-log processors redact `Authorization`, `x-api-key`, provider keys and password fields.
- Tenant isolation is enforced in services and, on tenant-scoped paths, by Postgres row-level
  security ([ADR-0010](adr/0010-tenant-isolation.md)).
- RBAC roles are `owner`, `admin`, `developer` and `viewer` per organization, plus a platform-admin
  flag for global configuration such as providers, models and pricing.

### 6.4 Observability

- OpenTelemetry traces cover the FastAPI, HTTPX, SQLAlchemy and Redis instrumentation, plus custom
  spans: `modelmesh.route`, `modelmesh.rate_limit`, `modelmesh.cache.lookup`,
  `modelmesh.budget.open`, `modelmesh.provider.attempt`, and `modelmesh.job` in the worker. See
  [OBSERVABILITY.md](OBSERVABILITY.md).
- Span attributes carry ids, model, provider, token counts and status. They never carry prompt text.
- Prometheus metrics come from `prometheus_client` on `/metrics`. Logs are structlog JSON with
  `request_id`, `trace_id` and `span_id`.

## 7. Deployment topology

The development target is Docker Compose with these services:

- `postgres` (pgvector image)
- `redis`
- `api`
- `worker`
- `dashboard` (Nginx serving the SPA and proxying the API)
- `migrate` (one-shot: migrations and catalog sync)
- optional `observability` profile: Jaeger (receives OTLP directly) and Prometheus with alert
  rules. No collector or Grafana is shipped.

See [DEPLOYMENT.md](DEPLOYMENT.md).

Production-like deployment is documented, not automated. The spec requires asking before any
external deployment.

## 8. Scale assumptions (design targets, not measurements)

- A single gateway replica should add low single-digit milliseconds of overhead at p50 for cache
  misses, excluding provider latency. **Measured in Phase 9** with the mock provider: 1 ms p50
  server-recorded at one client on a laptop, growing with queueing once one process saturates
  (about 110–120 req/s). See [BENCHMARKS.md](BENCHMARKS.md).
- Hot-path writes per request: one Postgres transaction for request, attempts and usage. The
  design aimed for two Redis calls; the implementation makes about 8 Redis round trips per
  request (auth cache, rate limits, concurrency slot, budget reserve and settle, breaker and
  router stats). Consolidating them is on the [roadmap](ROADMAP.md).
- The `requests` and `usage_records` tables are designed for monthly range partitioning. It is not
  enabled initially (see DATABASE_DESIGN §6).

## 9. Requirement gaps and how this design resolves them

| # | Gap or ambiguity in the brief | Resolution in this design |
|---|---|---|
| 1 | Dashboard auth mechanism not specified | Email + password (argon2id), short-lived JWT access tokens, and rotating refresh tokens in an httpOnly cookie. OIDC SSO is planned. |
| 2 | Who manages providers, models and pricing | Platform admins (`users.is_platform_admin`). Orgs can only restrict them, through access policies. |
| 3 | "User"-level rate limits: dashboard user or end user? | The end user, identified by the OpenAI-compatible `user` field. |
| 4 | Tool/function calling not mentioned | The canonical schema includes tools and tool calls. Adapter support is scheduled after the core text path and marked *planned* until done. |
| 5 | No embeddings endpoint required | `POST /v1/embeddings` is planned. The embeddings abstraction is built in Phase 5 for semantic caching. |
| 6 | No authoritative pricing source | Pricing comes from a seed file with `as_of` and `source_url` per entry, editable by admins and versioned. Operators must verify prices. The docs never claim they are current. |
| 7 | Platform keys vs bring-your-own-key | Platform credentials from env first. Per-org BYOK with AES-GCM envelope encryption is planned. |
| 8 | A/B "evaluation criteria" need a quality signal for live traffic | Operational metrics (latency, cost, error rate), plus `POST /v1/feedback` scores tied to `request_id`, plus links to offline eval runs. |
| 9 | Retention defaults | Payload logging is off by default (metadata only). When enabled, payloads are kept for 30 days by default (1–365). Request and audit-log retention are off unless an organization sets them (minimums 31 and 90 days), because silently deleting billing and audit history is the riskier default. *(Phase 0 proposed a 365-day audit default; changed in Phase 9.)* |
| 10 | Currency | USD only. A `currency` column exists so other currencies can be added later. |
| 11 | Usage for streams or providers that don't report it | Estimated with a tokenizer and stored with `usage_source = 'estimated'`. |
| 12 | Gemini: AI Studio or Vertex AI | The AI Studio (Generative Language) API with an API key first. Vertex is planned. |
| 13 | Budget behavior when Redis is down | Fail-closed for hard budgets (configurable). See §6.2. |
| 14 | "Max latency" routing without historical data | The constraint is reported as *unverifiable* in the route explanation. Policy chooses whether such candidates are admitted (default: admit, ranked last). |
| 15 | Quality-aware routing | Only enabled when a policy names an evaluation run or benchmark that produced scores for the candidate models. Otherwise the strategy refuses to run and says why. *(Not implemented; see ROADMAP.)* |
