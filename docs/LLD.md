# ModelMesh — Low-Level Design

> Status: **§1, §2 and the tenancy and auth parts of §14 are implemented (Phase 1)**. The other
> sections are design contracts for later phases. The signatures below are contracts that implementation will follow.
> Where implementation deviates, this document is updated in the same change.

## 1. Backend package layout

```
backend/app/
├── main.py                  # app factory: middleware, routers, lifespan (pools, OTel)
├── core/                    # settings, errors, ids (UUIDv7), security primitives, clock
├── api/
│   ├── deps.py              # FastAPI dependencies: db session, redis, auth contexts
│   ├── errors.py            # exception -> OpenAI-style error envelope
│   ├── gateway/             # /v1/* routers (thin)
│   └── admin/               # /admin/v1/* routers (thin)
├── database/
│   ├── base.py              # DeclarativeBase, naming conventions, mixins
│   ├── session.py           # async engine + sessionmaker; services commit explicitly
│   └── models/              # ORM models, one file per aggregate
├── tenants/                 # orgs, projects, users, memberships, api keys, RBAC, access policies
├── providers/
│   ├── base.py              # BaseLLMProvider, capability flags
│   ├── schemas.py           # canonical ChatRequest / ChatResponse / StreamEvent / Usage
│   ├── errors.py            # ProviderError + ProviderErrorKind
│   ├── registry.py          # ProviderRegistry (DI container for adapters)
│   ├── openai.py  anthropic.py  gemini.py  mock.py
│   └── http.py              # shared httpx client factory, SSE line parser
├── routing/                 # candidate resolution, filters, strategies, explanations, policies
├── reliability/             # retry policy, circuit breaker, executor (attempt loop)
├── billing/                 # pricing registry, cost calculator, token estimation
├── usage/                   # usage recording, analytics queries
├── rate_limiting/           # Redis Lua scripts, limiter, budget manager, reservations
├── caching/                 # exact cache, semantic cache, embeddings abstraction, keys
├── prompts/                 # templates, versions, labels, renderer
├── experiments/             # experiments, assignment, analysis
├── evaluation/              # datasets, runner, metrics registry, judge, statistics
├── gateway/                 # ChatCompletionPipeline (orchestration), streaming, idempotency
├── observability/           # logging (structlog + redaction), tracing, metrics
└── workers/                 # job queue, job handlers, __main__
```

The conventions in each domain module are:

- `schemas.py` holds Pydantic I/O models.
- `service.py` holds use cases. These are small, focused classes or functions, not one god-service.
- `repository.py` holds the SQLAlchemy queries. Each takes a `TenantContext` or an explicit `org_id`.

## 2. Core primitives

### 2.1 Identifiers

UUIDv7 is generated in the application (`core/ids.py`), so primary keys are time-ordered and index
inserts stay local. Public resource ids are plain UUIDs. Request ids follow two rules:

- If the client sends `X-Request-ID` matching `^[A-Za-z0-9._-]{1,64}$`, it is echoed back and stored
  as `client_request_id`.
- The gateway always generates its own UUIDv7 `request_id`.

### 2.2 Settings

`core/settings.py` uses `pydantic-settings` and reads env vars and `*_FILE` secret files (Docker
secrets). Nested groups: `database`, `redis`, `security`, `providers.{openai,anthropic,gemini}`,
`gateway`, `cache`, `observability`. Secrets are typed `SecretStr`, which keeps them out of repr and
logs.

### 2.3 Transactions

Services own transaction boundaries and call `session.commit()` at the end of each use case. The
request-scoped session dependency only closes the session, which rolls back anything left
uncommitted. No ORM `relationship()`s are declared, so a service that inserts a parent and its
children in one transaction calls `flush()` after adding the parent. Integrity errors are mapped
to API errors only for the specific constraint expected (`core/db_errors.py`). Any other
integrity error propagates as a 500, so bugs are not mislabeled as conflicts.

### 2.4 Errors

```python
class AppError(Exception):
    status_code: int
    error_type: str           # "invalid_request_error", "rate_limit_error", ...
    code: str | None          # machine-readable, e.g. "budget_exceeded"
    message: str              # safe for clients; never contains secrets or provider raw bodies
    param: str | None = None
    retry_after_s: float | None = None
```

One exception handler maps every `AppError` to the envelope in API_DESIGN §2. Unhandled exceptions
become `500 internal_error`: the stack trace is logged and the client gets only the `request_id`.

## 3. Provider layer

### 3.1 Canonical schemas (`providers/schemas.py`)

```python
# Requests are Pydantic (validated at the edge); responses and stream events are slotted
# dataclasses (built on the hot path, never validated twice).
ContentPart = Annotated[TextPart | ImagePart, Field(discriminator="type")]

class ChatMessage(BaseModel):
    role: Literal["system", "developer", "user", "assistant"]
    content: str | list[ContentPart]
    name: str | None = None
    # tool / tool_calls: planned (function calling is out of v1 scope)

class ChatRequest(BaseModel):                     # provider-agnostic, extra="forbid"
    model: str                                    # provider-native model id (after routing)
    messages: list[ChatMessage]                   # min 1
    temperature: float | None                     # 0..2
    top_p: float | None                           # 0..1
    max_tokens: int | None                        # >= 1
    stop: list[str] | None                        # <= 16 entries
    seed: int | None
    response_format: ResponseFormat | None        # text | json_object | json_schema
    user: str | None

@dataclass(slots=True)
class Usage:
    input_tokens: int          # TOTAL prompt tokens, including cached reads and cache writes
    output_tokens: int         # includes reasoning / thinking tokens (billed as output)
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0                   # Anthropic cache creation
    reasoning_tokens: int = 0                     # informational subset of output_tokens
    source: Literal["provider", "estimated"] = "provider"

@dataclass(slots=True)
class ChatResponse:
    id: str; provider: str; model: str            # provider-reported model
    content: str
    finish_reason: FinishReason                   # stop | length | content_filter | tool_calls | other
    usage: Usage | None                           # None => gateway estimates

StreamEvent = StreamDelta(text) | StreamUsage(usage) | StreamFinish(finish_reason)
```

`Usage.input_tokens` is always the total, so every vendor's numbers mean the same thing.
Anthropic reports uncached input apart from cache reads and writes, so the adapter adds the three
together. Gemini's `thoughtsTokenCount` and OpenAI's `reasoning_tokens` are folded into
`output_tokens`, because both vendors bill them as output.

### 3.2 Interface (`providers/base.py`)

```python
class BaseLLMProvider(ABC):
    name: ClassVar[str]                           # "openai" | "anthropic" | "gemini" | "mock"

    def __init__(self, config: ProviderConfig, http: httpx.AsyncClient) -> None: ...

    @abstractmethod
    async def list_models(self) -> list[ProviderModelInfo]: ...

    @abstractmethod
    async def complete(self, req: ChatRequest, *, timeout: Timeout) -> ChatResponse: ...

    @abstractmethod
    def stream(self, req: ChatRequest, *, timeout: Timeout) -> AsyncIterator[StreamEvent]: ...

    @abstractmethod
    def normalize_error(self, exc: Exception, response: httpx.Response | None) -> ProviderError: ...
```

Each adapter owns its translation to and from the vendor wire format, and nothing else. Retries,
breakers and accounting live outside adapters. The `httpx.AsyncClient` is injected, which is how
tests mount `respx` mocks and how connection pools are shared per provider.

`ProviderRegistry` is built at startup from settings. A provider is enabled only if its credentials
are present. The mock provider is enabled by `MOCK_PROVIDER_ENABLED=true`, which is the default in
dev and CI. The gateway asks the registry for adapters by name and never imports a concrete adapter.

### 3.3 Normalized errors

```python
class ProviderErrorKind(StrEnum):   # policy table: providers/errors.py::POLICIES
    RATE_LIMITED      # 429                          retry: yes (honor retry-after)  fallback: yes
    QUOTA_EXCEEDED    # billing / daily quota gone   retry: no                       fallback: yes
    OVERLOADED        # 503/529, "overloaded"        retry: yes                      fallback: yes
    SERVER_ERROR      # 500/502/504                  retry: yes                      fallback: yes
    TIMEOUT           # connect/read timeout         retry: yes*                     fallback: yes
    CONNECTION        # DNS/TLS/reset                retry: yes                      fallback: yes
    AUTHENTICATION    # 401/403 from provider        retry: no                       fallback: yes (other provider)
    CONTEXT_LENGTH    # input too long               retry: no                       fallback: yes, only to larger-context model
    CONTENT_FILTER    # provider safety refusal      retry: no                       fallback: policy (default no)
    INVALID_REQUEST   # 400 other                    retry: no                       fallback: no (client error, surfaced)
    INVALID_RESPONSE  # unparseable / schema drift   retry: yes (once)               fallback: yes
    NOT_FOUND         # model unknown                retry: no                       fallback: yes
```

\*A read timeout after the request was fully sent may already have been billed by the provider.
Such retries count against the attempt budget and are tagged `possibly_billed=true` on the attempt
record, so cost reports can show the uncertainty.

### 3.4 Vendor mapping notes

| Concern | OpenAI (`/v1/chat/completions`) | Anthropic (`/v1/messages`) | Gemini (`:generateContent`) |
|---|---|---|---|
| System prompt | `system`/`developer` message | top-level `system` string | `systemInstruction` |
| Roles | pass-through | consecutive same-role messages merged; must start with `user` | `assistant`→`model`; merged |
| `max_tokens` | sent as `max_completion_tokens` (configurable per provider for older OpenAI-compatible servers) | **required**; defaults to model's `default_max_output_tokens` | `generationConfig.maxOutputTokens` |
| Stop | `stop` | `stop_sequences` | `generationConfig.stopSequences` |
| JSON mode | `response_format` | emulated: appended system instruction (output validated by the caller) | `responseMimeType: application/json` (+ `responseJsonSchema`) |
| Streaming | SSE `data:` chunks, `[DONE]`; `stream_options.include_usage` | SSE events `message_start`, `content_block_delta`, `message_delta` (usage), `message_stop` | `:streamGenerateContent?alt=sse` |
| Usage | `usage.prompt_tokens`, `completion_tokens`, `prompt_tokens_details.cached_tokens`, `completion_tokens_details.reasoning_tokens` | `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`; `output_tokens` (cumulative in `message_delta`) | `promptTokenCount`, `candidatesTokenCount` + `thoughtsTokenCount`, `cachedContentTokenCount` |
| Retry-After | header `retry-after`, `x-ratelimit-reset-*` | header `retry-after` | `RetryInfo` in error details |
| Finish reason | `stop/length/tool_calls/content_filter` | `end_turn/max_tokens/stop_sequence/tool_use` | `STOP/MAX_TOKENS/SAFETY/RECITATION` |

The mock provider (`providers/mock.py`) runs in-process. Its output is deterministic, and token
counts come from the text at about 4 characters per token. The model id picks a base behavior and
`+`-separated fault modifiers:

| Part | Meaning |
|---|---|
| `echo` / `lorem` / `json` | base output |
| `latency-<N>ms`, `tpt-<N>ms` | delay before first token, delay between tokens |
| `fail-rate-<p>` | server error with probability p (seedable RNG) |
| `error-<400\|401\|404\|429\|500\|503\|quota\|context\|content-filter>` | always fail with that kind |
| `timeout` | sleep for the read timeout, then raise TIMEOUT |
| `invalid-response`, `abort-after-<N>`, `no-usage` | malformed body, mid-stream disconnect, missing usage |

For example, `mock/echo+latency-200ms+fail-rate-0.3`. This drives the reliability, failure and
load tests without paid keys. The mock is on by default outside `ENV=prod`; set
`MOCK_PROVIDER_ENABLED` to override.

## 4. Routing engine

### 4.1 Inputs and outputs

```python
@dataclass(frozen=True)
class RoutingContext:
    tenant: TenantContext
    requested_model: str              # "openai/gpt-4o-mini" | "fast" (alias) | "auto"
    required_caps: frozenset[Capability]   # derived: STREAMING, JSON_MODE, TOOLS, VISION
    est_input_tokens: int
    max_output_tokens: int
    constraints: RoutingConstraints   # max_cost_usd, max_latency_ms, providers/models allow/deny
    strategy_override: str | None     # only if policy allows client override
    request_id: UUID                  # seed for deterministic weighted choice

@dataclass(frozen=True)
class RoutingDecision:
    policy_id: UUID | None
    strategy: str
    candidates: list[ScoredCandidate]   # ordered: [primary, fallback1, ...]
    rejected: list[RejectedCandidate]   # with reason codes
    explanation: str                    # human-readable one-liner
```

### 4.2 Pipeline

1. **Resolve policy.** If the model is an alias or `auto`, look up the routing policy with that
   name, checking the project first, then the org, then the platform default. An explicit
   `provider/model` uses that model as the primary and takes fallbacks from the policy's `fallback`
   section, if any.
2. **Build the candidate set** from the policy's candidate list, or from all active models for `auto`.
3. **Apply hard filters**, in this order. Each rejection records a reason code.
   - `access_policy`: tenant allow/deny lists for providers and models
   - `provider_unconfigured`: no credentials
   - `model_inactive`
   - `capability_missing`
   - `context_window`: `est_input + max_output > context_window`
   - `circuit_open`
   - `max_cost`: estimated cost from the current pricing version
   - `max_latency`: rolling p95 from Redis; `unverifiable` if fewer than 20 samples
4. **Rank** the survivors with the strategy (§4.3).
5. **Truncate** to `policy.max_attempts_candidates` (default 3) and build the explanation.

### 4.3 Strategies (pluggable)

```python
class RoutingStrategy(Protocol):
    name: ClassVar[str]
    async def rank(self, cands: list[Candidate], ctx: RoutingContext,
                   stats: ModelStatsReader) -> list[ScoredCandidate]: ...
```

| Strategy | Score | Data source |
|---|---|---|
| `explicit` | requested model first, then policy fallbacks in order | config |
| `priority` | policy-assigned integer priority | config |
| `lowest_cost` | estimated request cost (input + max output) | pricing registry |
| `lowest_latency` | rolling p50 (or p95, configurable); models without stats ranked last | Redis stats |
| `availability` | rolling success rate over the last N minutes, priority as tie-break | Redis stats + breaker |
| `capability` | the filter step does the work; ranks by priority | model registry |
| `weighted` | deterministic weighted choice: `hash(request_id) mod Σweights`; the rest are ordered by weight | config |
| `quality` | mean score of a named metric from a referenced eval run; **refuses** if the run has no score for a candidate | evaluation results |

Strategies register in a dict keyed by `name`, so adding one is a single file. Every
`ScoredCandidate` carries `score` and `score_inputs` (for example
`{"est_cost_usd": 0.00041, "price_version": 7}`), which go into the explanation.

### 4.4 Rolling model stats (Redis)

- `mm:stats:{provider}:{model}:lat` is a list of the last 200 successful latencies (`LPUSH` +
  `LTRIM`). p50 and p95 are computed in-process, with a 5 s local cache.
- `mm:stats:{provider}:{model}:{minute}` is a hash with `ok` and `err` counts and a 15 min TTL. The
  success rate is the sum over the last N buckets.

## 5. Reliability engine

### 5.1 Executor

```python
class ReliableExecutor:
    async def execute(self, decision: RoutingDecision, req: CanonicalRequest,
                      budget: BudgetHandle) -> ExecutionResult: ...
    async def execute_stream(...) -> StreamExecution: ...
```

The attempt loop below is pseudocode.

```
deadline = now + policy.request_deadline_s           # default 120s, stream 300s
for cand in decision.candidates:
    if not breaker.allow(cand): record(skipped_circuit_open); continue
    if cand is not primary:
        if not policy.fallback_enabled: break
        budget.adjust_reservation(cand)               # re-estimate with cand's price; may raise
    for attempt in 1..retry.max_attempts_per_candidate:     # default 2
        try: resp = await adapter.complete(req_for(cand), timeout=min(cand.timeout, deadline-now))
        except ProviderError as e:
            breaker.record_failure(cand, e.kind)
            record_attempt(cand, e)
            if not e.retryable or attempt == max: break      # -> maybe fallback
            sleep(backoff(attempt, e.retry_after))            # stop if it would exceed deadline
            continue
        breaker.record_success(cand); return resp
    if not e.fallback_eligible: raise e
raise AllCandidatesFailed(attempts)
```

**Backoff** is `min(cap, base * 2^(n-1))` with full jitter (`uniform(0, that)`). When the provider
sends `retry-after`, the delay is `max(retry_after, jittered)`, and the retry is skipped (so the
loop moves to the next candidate) if that delay is longer than `retry.max_retry_after_s` (default
10 s).

**Total attempt cap** across all candidates defaults to 4, so one request can never fan out without
bound.

### 5.2 Circuit breaker

The breaker is keyed by `provider:model`. Its state is a Redis hash `mm:cb:{key}`, and every
transition runs in a single Lua script, so concurrent gateway replicas agree on the state.

```mermaid
stateDiagram-v2
    [*] --> CLOSED
    CLOSED --> OPEN: failures in window >= threshold AND failure_rate >= rate_threshold AND calls >= min_calls
    OPEN --> HALF_OPEN: now >= opened_at + recovery_timeout
    HALF_OPEN --> CLOSED: success_count >= half_open_successes
    HALF_OPEN --> OPEN: any failure (recovery_timeout doubles, capped)
```

| Parameter | Value |
|---|---|
| Sliding window | 60 s |
| `min_calls` | 10 |
| `rate_threshold` | 50 % |
| `recovery_timeout` | 30 s, backing off to a cap of 5 min |
| `half_open_max_probes` | 3 concurrent probes, enforced with an `INCR` probe token and TTL |
| `half_open_successes` | 2 |

Only these error kinds count as failures: `TIMEOUT`, `CONNECTION`, `SERVER_ERROR`, `OVERLOADED`,
`INVALID_RESPONSE`, `RATE_LIMITED`. Client errors and content filters do not trip the breaker.

Each process mirrors the state locally for 1 s, so `allow()` usually costs no network round trip.
If Redis is unavailable, the breaker runs fully in-process.

Metrics: `mm_circuit_state{key}` gauge (0/1/2) and `mm_circuit_transitions_total{key,from,to}`.

### 5.3 Idempotency (duplicate requests)

When a request carries the `Idempotency-Key` header, the gateway stores `SET mm:idem:{org}:{key} NX`
with an `in_progress` marker and a 10 min TTL.

- If the key already exists and is `in_progress`, the request gets `409 idempotency_in_progress`.
- If it holds a completed result, the stored response is replayed for 24 h, with the header
  `X-ModelMesh-Idempotent-Replay: true`. A replay creates no new usage.
- Streaming requests with an idempotency key are rejected with 400 in v1.

## 6. Billing and usage

### 6.1 Pricing registry

`model_pricing` rows are versioned and immutable. A price change inserts a new row with
`effective_from`; the previous row is closed by setting its `effective_to`. The registry caches the
active price per model in-process and refreshes it on admin changes through a Redis pub/sub
`mm:pricing:changed` message, or every 60 s as a backstop.

Cost is computed with `Decimal` and stored as `NUMERIC(20,10)`:

```
cost = (input_tokens - cached_input_tokens - cache_write_tokens) * input_price_per_mtok / 1e6
     + cached_input_tokens * cached_input_price_per_mtok / 1e6
     + cache_write_tokens  * cache_write_price_per_mtok  / 1e6
     + output_tokens       * output_price_per_mtok       / 1e6
```

`input_tokens` is the total (see §3.1), so cached reads and cache writes are subtracted before the
base input price is applied. Without that, they would be billed twice.

Every usage record stores the `pricing_id` it used. **Recalculation** is an admin job over a date
range and model: it recomputes cost with a chosen pricing row, sets `cost_usd`, `pricing_id` and
`recalculated_at`, keeps `original_cost_usd`, and writes an audit-log entry with the aggregate
delta.

### 6.2 Token estimation

`billing/tokens.py` estimates token counts:

- `tiktoken` (o200k / cl100k) for OpenAI models
- a `chars / 3.5` heuristic plus a per-provider correction factor for others

Estimates are used for routing cost, TPM pre-charge, budget reservation, and as a fallback when a
provider reports no usage, in which case the record gets `usage_source='estimated'`.

## 7. Rate limiting and budgets

### 7.1 Scopes and limits

The scopes are `global → organization → project → api_key → end_user`. `limit_policies` rows
attach `rpm`, `tpm`, `max_concurrent`, `daily_tokens` and `monthly_tokens` to a scope. The most
restrictive applicable limit wins.

### 7.2 Atomic admission (one Lua call)

`limits_admit.lua` receives every applicable key and limit for the request and works in two passes:

1. **Check all.** It checks:
   - RPM: a sliding-window counter with two fixed buckets weighted by elapsed fraction
   - TPM: the same structure, pre-charged with `est_input + max_output`
   - concurrency: a ZSET of leases, after `ZREMRANGEBYSCORE` drops expired leases
   - daily and monthly token counters

   If any check fails, the script returns the scope, the limit and a `retry_after`, and **increments
   nothing**.
2. **Apply all.** It increments the counters and adds the concurrency lease, which has a 10 min TTL
   score as a crash safeguard.

`limits_settle.lua` corrects the TPM and token counters by `actual - estimated`, which can be
negative, and removes the concurrency lease.

Accuracy note: the sliding-window approximation can over-admit by at most the weighted share of the
previous window at boundaries. The Phase 9 rate-limiter accuracy test measures this directly, and
the result will be reported rather than assumed.

### 7.3 Budget reservation protocol ([ADR-0005](adr/0005-budget-reservations.md))

```mermaid
sequenceDiagram
    participant G as Gateway
    participant R as Redis (budget.lua)
    participant P as Postgres
    G->>R: RESERVE(req_id, budgets[], est_cost, ttl=deadline+60s)
    alt any hard budget: spent+reserved+est > limit
        R-->>G: DENY(budget_id) → 402 budget_exceeded
    else
        R-->>G: OK (+ warning thresholds crossed)
    end
    Note over G: provider call(s), on fallback ADJUST(req_id, new_est)
    G->>R: SETTLE(req_id, actual_cost): reserved -= est, spent += actual
    G->>P: insert usage_record + budget_reservation(status=settled)
    Note over R,P: reaper job: expired reservations → RELEASE, row status=expired
    Note over R,P: reconcile job: spent = SUM(usage_records.cost) per budget period
```

Each budget has a Redis hash `mm:budget:{budget_id}:{period_key}` with fields `spent` and
`reserved`, stored in micro-USD integers so `HINCRBY` stays exact. There is also a reservation hash
`mm:resv:{req_id}`, and a ZSET `mm:resv:exp` scored by expiry for the reaper.

The estimate uses `max_tokens`, or the model's `default_max_output_tokens` when the request leaves
it unset, so it is an **upper bound**. Overspend is therefore limited to cases where a provider
bills beyond `max_tokens`, which is not expected, or to concurrent requests that slip through
between reconciliation corrections.

Warning thresholds such as 50/80/100 % are recorded the first time each is crossed in a period
(using `HSETNX`). Each crossing emits an audit event and a metric.

### 7.4 Implementation notes (Phase 4)

What was built differs from §6–7.3 in these places. The full description is in
[COST_ACCOUNTING.md](COST_ACCOUNTING.md).

- **Token estimation** is `chars / 4` plus per-message overhead for every provider. `tiktoken` is
  not used: estimates only feed upper-bound reservations and are replaced by provider usage at
  settlement.
- **Price refresh** uses the catalog snapshot's TTL cache (10 s) plus in-process invalidation on
  admin writes, not Redis pub/sub. A replica sees another replica's price change within the TTL.
- **Admission order:** route first (in memory), then rate limits, so the TPM pre-charge uses the
  chosen model's output cap. The budget reservation is made by an executor hook before each
  candidate. That gives budget-aware fallback: an unaffordable candidate is skipped (`skipped_budget`)
  rather than failing the request.
- **Reservations never shrink** before settlement, because a failed attempt may already have been
  billed.
- **Missing budget hashes** are seeded from Postgres inside the reserve path (Lua returns
  "needs seed", the gateway seeds with `HSETNX`, then retries).
- **Rate limits during a Redis outage** fall back to a per-process implementation of the same
  algorithm. Budgets fail closed for hard budgets unless the organization sets
  `budget_fail_open`.
- **Maintenance** (reaper every 30 s, reconcile every 5 min) runs as an asyncio task in the API
  process until the Phase 6 job queue exists.

## 8. Caching

**Implemented (Phase 5).** Code: `app/caching/` (`policy.py` eligibility and configuration,
`keys.py` keys, `store.py` the two layers, `embeddings.py`, `service.py` the orchestration,
`admin.py` purge). Design decision: [ADR-0009](adr/0009-semantic-cache.md).

### 8.1 Configuration and eligibility

Configuration resolves in this order, each level overriding only the keys it sets:
platform defaults (`MM_CACHE_*` settings) → `organizations.settings.cache` →
`projects.settings.cache` → the request's `modelmesh.cache` block (`mode`, `ttl_s`,
`exact_output_required`). Settings keys: `mode` (`off` | `exact` | `semantic`, default `exact`),
`ttl_s` (default 3600, at most 7 days), `semantic_threshold` (default 0.95, 0.5–1.0),
`semantic_max_temperature` (default 0.3) and `exact_allow_sampling` (default false). Values are
validated when an admin writes them.

A request uses the cache only when all of these hold:

- the mode is not `off`;
- at least one routing candidate allows caching (`models.metadata.cache_enabled` is not `false`);
- **exact layer:** `temperature == 0` or a `seed` is set, unless `exact_allow_sampling` is on.
  An unset temperature counts as the provider default (1.0), so ordinary sampled requests are not
  cached;
- **semantic layer:** mode `semantic`, `temperature <= semantic_max_temperature`, no
  `json_schema` response format, `exact_output_required` not set, and the last message is a
  plain-text user message (no images, not an assistant turn).

Tool calling is not part of the v1 API, so requests with tools never reach the cache.
Streaming requests are eligible: a hit is replayed as SSE (§8.4).

### 8.2 Keys

```
namespace = sha256([org_id, project_id, requested_model, routing_policy_id,
                    routing_policy_version, strategy, prompt_version_id (Phase 7: null),
                    [org_generation, project_generation]])
exact key = sha256({messages, every generation parameter})
context   = sha256({all messages except the last, every generation parameter})
```

- "Every generation parameter" is the request body minus fields that cannot change the output:
  `model` (already in the namespace), `stream`, `stream_options`, `user` and `modelmesh`.
  `max_tokens` and `max_completion_tokens` are normalized to one key.
- Editing a routing policy bumps its `version`, which changes the namespace, so answers produced
  under the old routing are not served under the new one.
- The generations are Redis counters (`xcgen:o:{org}`, `xcgen:p:{project}`). Bumping one
  invalidates every exact entry under it in O(1); the old keys expire through their TTL.

### 8.3 Lookup

`ResponseCache.lookup` runs after routing and rate limits, before the budget reservation:

1. Read the two generations from Redis. If Redis is unavailable the request is served uncached
   with `cache_result = "bypass"`.
2. Exact layer: `GET xc:{namespace}:{key}` (JSON value).
3. Semantic layer, if planned and the exact layer missed: embed the final user message, then

   ```sql
   SELECT id, response, embedding <=> :vec AS distance FROM semantic_cache_entries
   WHERE organization_id = :org AND namespace = :ns AND context_hash = :ctx
     AND embedding_model = :model AND expires_at > now()
   ORDER BY distance LIMIT 1
   ```

   It is a hit when `1 - distance >= threshold`; `hit_count` is incremented. The table has an HNSW
   cosine index; the equality filters use `ix_semantic_cache_lookup`.
4. **Hit validity:** a cached answer is returned only if the model that produced it is still one
   of this request's routing candidates. Candidates have already passed access policy,
   capability, context-window and cost/latency checks, so a policy change that removes a model
   also stops its cached answers from being served.

`cache_result` is recorded on the request: `exact` or `semantic` (hit), `miss` (at least one
layer was consulted and nothing usable was found), `bypass` (caching applied but no layer could
be consulted: Redis down, or semantic-only with the embedder not ready), or null (caching did
not apply). The analytics hit rate is `(exact + semantic) / (exact + semantic + miss)`.

If the embedder is still loading or fails, only the semantic layer is skipped
(`mm_cache_requests_total{layer="semantic",result="unavailable"}`); the exact layer still works.

### 8.4 Hits

- **Non-streaming:** the usual completion body with the cached content and finish reason, the
  current model ref, `usage` all zero, `modelmesh.cost_usd = "0"`, `modelmesh.attempts = 0` and
  `modelmesh.cache = {result, similarity, source_request_id}`. Header `X-ModelMesh-Cache`.
- **Streaming:** role chunk, one content chunk, finish chunk, the usage chunk if
  `stream_options.include_usage`, then `[DONE]`. The request is logged before the stream is
  returned.
- **Accounting:** no provider attempt, no `usage_records` row, `requests.cost_usd = 0`, tokens
  null, `final_model_id` set to the model that produced the answer.
- **Limits and budgets:** rate limits (RPM, concurrency) apply to hits like any request; the
  token pre-charge is settled back to zero. No budget reservation is opened, so a hit is served
  even when the budget has no room for a provider call.

### 8.5 Store

After a successful provider response (non-streaming after the request log is written; streaming
after the last content chunk), the answer is stored when the lookup was a `miss`, the finish
reason is `stop` or `length`, the content is non-empty and the serving model allows caching.
The exact layer writes `SET ... EX ttl`; the semantic layer inserts a row reusing the embedding
computed during lookup. Store failures are logged and counted (`mm_dependency_errors_total`),
never raised. A request that errors or is cancelled mid-stream is never stored.

### 8.6 Embeddings

```python
class EmbeddingProvider(Protocol):
    model_id: str
    dimensions: int
    @property
    def state(self) -> Literal["not_loaded", "loading", "ready", "error"]: ...
    async def warm_up(self) -> None: ...
    async def embed(self, texts: list[str]) -> list[list[float]]: ...
```

- `FastEmbedProvider` (default, `MM_EMBEDDING_PROVIDER=fastembed`): `BAAI/bge-small-en-v1.5`,
  384 dimensions, ONNX on CPU, run in a worker thread. It is loaded in the background at startup
  (`MM_EMBEDDING_WARMUP`); requests skip the semantic layer until it is `ready`. `fastembed` is
  the optional `semantic` dependency extra, installed in the Docker image.
- `HashEmbeddingProvider` (`hash`): a deterministic bag-of-words and trigram hash, used by the
  test suite. It captures lexical overlap only and is not meant for production.
- `none` disables the semantic layer.
- Provider-hosted embeddings (OpenAI, Gemini) are **planned**, not implemented.
- `/ready` reports `checks.semantic_cache.embedder`; it never fails readiness.

A small probe of the real model on 10 hand-picked pairs (`backend/tests/live/test_fastembed.py`,
opt-in with `pytest -m embeddings`) gave paraphrases 0.953–0.985, same-template questions with a
different entity or number 0.779–0.856, and unrelated pairs about 0.40; one embedding took about
4 ms on the development machine's CPU. That is the basis for the 0.95 default; it is not a measure
of cache accuracy on real traffic. Numbers and named entities move this model's embeddings
little, so lowering the threshold raises the risk of serving an answer to a different question.

### 8.7 Invalidation and retention

- `POST /admin/v1/orgs/{org}/cache/purge` (Admin, audited): `organization` bumps the org
  generation; `project` bumps the project generation; `model` bumps the org generation (exact
  entries cannot be found by model) and deletes that model's semantic rows. All three delete the
  matching semantic rows.
- Expired semantic rows are deleted by the maintenance loop (§7.4) in batches of 5,000.
- Deleting a model cascades to its semantic rows.
- If Redis loses its data, the generations restart at 0. Semantic rows written under a higher
  generation are then unreachable until they expire: answers are lost, never served stale.

Metrics: `mm_cache_requests_total{layer=exact|semantic|all,result=hit|miss|unavailable|bypass}`,
`mm_cache_similarity` (histogram of semantic hit scores) and
`mm_cache_semantic_rows_expired_total`.

## 9. Gateway pipeline

Target order (all phases):

```
Authenticate → Validate → Idempotency → RenderPrompt → AssignExperiment → Route
  → Admit(limits) → CacheLookup → Admit(budget) → Execute(reliability) → Settle
  → Persist → CacheStore → Respond
```

**Implemented (Phases 3–7):** `ChatCompletionService` (`app/gateway/service.py`) runs
Authenticate → Validate → ResolvePrompt → AssignExperiment → RenderPrompt → Idempotency → Route →
Admit(rate limits) → CacheLookup → Admit(budget, per candidate) → Execute → usage and cost →
Settle → Persist → CacheStore → Respond.

- Rate limits run before the cache lookup so that hits count against RPM and concurrency. The
  budget is opened only on a miss, because a hit costs nothing.
- Experiment assignment runs before rendering because a variant may swap the prompt version.
  Requests enrolled in an experiment skip the cache lookup and store: a hit would hide the
  variant's latency and cost.
- The steps are small methods on one service rather than separate step objects. With this few
  steps, one explicit method body is easier to follow, and the steps it delegates to (router,
  executor, request log, idempotency store, prompt resolver, experiment assigner) are each
  tested on their own.

- The object graph is built once per process by `gateway/container.py` and stored on
  `app.state.gateway`. There is no global state, and tests build their own graph.
- The `requests` row stores `gateway_overhead_ms`: total time minus provider attempt time and
  retry sleeps.
- For streams, `ttft_ms` is the time to the first provider event.
- The request-log write is synchronous and best effort. A failed write is logged and counted
  (`mm_request_log_failures_total`) and does not fail the response, which the provider has
  already produced.
- OTel spans per step are added in Phase 9. Phase 3 relies on the FastAPI request span.

## 10. Prompts

**Implemented (Phase 7).** Code: `app/prompts/` (`render.py`, `resolver.py`, `service.py`).
Usage guide: [PROMPTS_AND_EXPERIMENTS.md](PROMPTS_AND_EXPERIMENTS.md).

**Templates** ([ADR-0011](adr/0011-logic-free-prompt-templates.md)):
- A template is a list of `{role, content}` text messages with `{{ name }}` placeholders.
- Variables are declared by a JSON Schema of `type: object`. Its `properties` are the allowed
  names; a property's `default` fills a missing value.
- When a version is written, every placeholder must be declared. Stray `{{`/`}}` is rejected
  as a probable typo.
- When rendering:
  - undeclared variables, missing variables and schema violations all return 400
    `prompt_render_failed`;
  - substitution is a single `re.sub` pass, so inserted values are never re-scanned;
  - non-string values are inserted as JSON.

**Versions and labels:**
- A version starts as `draft`, which can be edited. It is then `published`, after which a
  `BEFORE UPDATE` trigger rejects any change to content, number or `published_at`.
- A published version can later be `archived`, but not while a label points at it.
- Labels (`production`, `staging`, ...) point only at published versions. Moving a label is
  how a release or a rollback happens, and each move writes an audit entry with
  `from_version` and `to_version`.

**Gateway use** (`modelmesh.prompt: {name, version | label, variables}`):
- The default label is `production`.
- The rendered messages come first; the request's own `messages` are appended after them.
- `model` may be omitted when the version has a `default_model`. Its `default_params` fill only
  the parameters the request leaves unset.
- Gateway traffic can use only published versions. Prompt tests and evaluation runs may use
  drafts by number.
- The version id is recorded on the `requests` row (`prompt_version_id`), returned in
  `modelmesh.prompt`, and part of the cache namespace.

**Caching in the resolver:**
- Label lookups are cached per process for `PROMPT_CACHE_TTL_S` (default 5 s). The process
  that moves a label invalidates its own cache immediately.
- Published versions are immutable, so they are cached without expiry, up to 2,048 of them.
  Drafts are never cached.

**Prompt tests** (`POST .../versions/{v}/test`) run one request through `ChatCompletionService`
with `source = prompt_test`. Routing, reliability, budgets and accounting apply; rate limits and
the cache do not.

## 11. Experiments

**Implemented (Phase 7).** Code: `app/experiments/` (`assign.py`, `analysis.py`,
`service.py`, `feedback.py`).

```
bucket  = int(sha256(f"{experiment_id}:{unit_id}").hexdigest()[:8], 16) % 10_000
variant = first v (by ordinal) where bucket < cumulative weight(v)     # weights in basis points
```

**Eligibility and assignment:**
- An experiment matches requests by requested `model`, by managed prompt name, or by both. At
  most one experiment may be running per `(project, match)`, enforced by a partial unique
  index.
- If several running experiments match a request (for example one on the model only and one on
  model plus prompt), the most specific wins, and ties go to the one started first. A request
  is enrolled in at most one experiment.
- Only `source = gateway` requests inside `[starts_at, ends_at)` are enrolled.
- `unit_id` depends on `assignment_unit`:
  - `request`: the request id;
  - `end_user`: the request's `user` field;
  - `api_key`: the key id.
- When the unit is missing (no `user`, or no key), the request is **not enrolled**: assigning
  it at random would break per-unit consistency.

**What a variant can change:**
- `model`, which replaces the requested model;
- `prompt_version`, a version of the matched prompt (published versions only, checked on
  start).

**Recording:**
- The assignment row (`experiment_assignments`: request id, variant, unit, bucket) is written in
  the same transaction as the request row.
- `requested_model` keeps what the client asked for.
- The response carries `modelmesh.experiment` and `X-ModelMesh-Experiment`.

**Lifecycle:**
- `draft → running ⇄ paused → completed`.
- Variants are fixed after the first start.
- Starting re-validates variant models against current routing policies, and checks that prompt
  versions are published.
- Completing stores the final analysis in `experiments.result`.
- The recurring worker job `experiments.complete_expired` (every 60 s) completes running
  experiments whose `ends_at` has passed.
- Running experiments are cached per process for `EXPERIMENT_CACHE_TTL_S` (default 5 s). The
  process that changes an experiment invalidates its own cache immediately.

**Analysis** (`analysis.py`, numpy via `app/evaluation/stats.py`). Each variant is compared with
the control (ordinal 0) on four metrics:

| Metric | Data | Test |
|---|---|---|
| `error_rate` | all enrolled requests (`status != success` is an error) | two-proportion z-test (pooled), normal CI of the difference |
| `latency_ms` | successful requests | bootstrap CI of the difference in means |
| `cost_usd` | successful requests with a known cost | bootstrap CI of the difference in means |
| `feedback_score` | requests with `POST /v1/feedback` scores | bootstrap CI of the difference in means |

**Verdicts:**
- A comparison is `insufficient_data` while either side has fewer than
  `min_samples_per_variant` values (default 200, counted per metric).
- Otherwise it is `variant_better`, `control_better` or `no_significant_difference` at the
  per-comparison alpha. That alpha is Bonferroni-corrected when there are several non-control
  variants.

**Overall status (primary metric only):**
- `winner`, naming either the best significantly-better variant or the control when the
  control beats every variant;
- otherwise `insufficient_data`, `no_significant_difference` or `inconclusive`.

**Limitations reported:**
- `interim_result` while running (repeated looks inflate false positives);
- `multiple_comparisons`;
- `sparse_feedback`;
- `truncated` (beyond 500,000 assignments);
- `live_traffic` (provider-side variation over time).

**Feedback.** `POST /v1/feedback` takes `{request_id, score 0..1, label?, comment?}`, with one
row per request; the last write wins. The request must belong to the key's project; otherwise
the response is 404.

## 12. Evaluation engine

**Implemented (Phase 6).** Full description, including the metric table, statistics and
limitations: [EVALUATION_ENGINE.md](EVALUATION_ENGINE.md). Code: `app/evaluation/`
(`datasets.py`, `runs.py`, `executor.py`, `metrics.py`, `judge.py`, `stats.py`, `report.py`).

### 12.1 Pipeline

```mermaid
flowchart LR
    DS["Dataset version<br/>(immutable)"] --> TC["Test cases"]
    TC --> PLAN["Missing pairs<br/>case x target x repetition"]
    PLAN --> EXEC["N concurrent workers<br/>(run.concurrency)"]
    EXEC --> RES["Result per pair<br/>output, usage, latency, error"]
    RES --> SCORE["Scorers<br/>metric registry"]
    SCORE --> AGG["Aggregation<br/>mean, CI, pass rate, p50/p95, cost"]
    AGG --> CMP["Comparison report<br/>paired tests between targets"]
```

- A **target** is `{label, model (ref, bare name or policy alias), params, prompt?}`. A target
  with a `prompt` renders that managed prompt for every case, using the case's
  `input.variables`; a label is pinned to its version id when the run is created
  (`evaluation_run_targets.prompt_version_id`).
- A run is created and enqueued in one transaction. The worker processes the missing
  `(case, target, repetition)` pairs with `run.concurrency` coroutines. Results are inserted with
  `ON CONFLICT DO NOTHING` on the unique pair key, so a crashed run **resumes**.
- Execution calls `ChatCompletionService.complete` (routing, reliability, providers, budgets,
  accounting) in-process with `GatewayContext.source = "evaluation"`. Requests and usage records
  carry `source = 'evaluation'` and count toward cost analytics and project budgets. Evaluation
  calls skip rate limits and the response cache.
- The run stops early, keeping its results, on cancellation (polled every 2 s), at
  `max_cost_usd` (target plus judge spend), or when a hard budget refuses a call.

### 12.2 Metrics

```python
class Metric(ABC):
    name: ClassVar[str]
    kind: ClassVar[Literal["binary", "continuous"]]
    requires_reference: ClassVar[bool]
    model_graded: ClassVar[bool]
    class Config(BaseModel): ...          # validated when the run is created
    async def score(self, data: ScoringInput, cfg, services: MetricServices) -> MetricScore
        # MetricScore(value: float | None, passed: bool | None, details: dict)
```

The built-in metrics are `exact_match`, `contains`, `regex_match`, `json_valid`, `json_schema`
(jsonschema, draft 2020-12), `numeric_tolerance`, `semantic_similarity` (local embedding
cosine against the reference) and `llm_judge`. A `None` value means "not scorable"; such values
are counted and excluded from aggregates.

Run-level aggregates are latency p50 and p95, tokens, target and judge cost, cost per success,
and failure rate.

### 12.3 LLM-as-a-judge

- The rubric (criteria, 1–5 anchors, pass score) is stored in the run config. The judge must
  return JSON `{score, rationale}`, which is validated. Content in the prompt is tag-delimited
  and angle-bracket-escaped against injection.
- Each result stores `judge_model`, `judge_provider`, `prompt_version` (`judge-v1`) and
  `rubric_hash`.
- Limitation flags are recorded per run:
  - `self_preference_risk`, when the judge's provider equals a target's
  - `judge_without_reference`
  - `judge_parse_failures`
- Reports label judge scores as *model-graded* and show them separately from deterministic
  metrics.

### 12.4 Statistics (numpy)

- Per target and metric: n, mean, std, and a 95 % percentile-bootstrap CI (2,000 resamples,
  fixed seed for reproducibility). Pass rates also get a Wilson interval.
- Pairwise comparison, pairing on the same case and repetition:
  - binary metrics: an exact McNemar test (binomial on discordant pairs)
  - continuous metrics: a paired bootstrap CI of the mean difference
- Comparisons with fewer than 30 paired results get the verdict `insufficient_data`, whatever
  the p-value. No multiple-comparison correction is applied; the report says so.

## 13. Workers and job queue

**Implemented (Phase 6).** Code: `app/workers/queue.py`, `worker.py`, `runtime.py`. Run with
`python -m app.cli worker` (the Compose `worker` service).

The `jobs` table holds `id, kind, payload jsonb, status, priority, run_after, attempts,
max_attempts, locked_by, locked_until, last_error, dedupe_key, organization_id, finished_at`.
Workers claim with:

```sql
UPDATE jobs SET status='running', locked_by=:w, locked_until=now()+:lease, attempts=attempts+1
WHERE id = (SELECT id FROM jobs WHERE status IN ('queued','retry') AND run_after <= now()
              AND kind = ANY(:handled_kinds)
            ORDER BY priority, run_after FOR UPDATE SKIP LOCKED LIMIT 1)
RETURNING *;
```

- Each job's handler runs in its own task, with a heartbeat every lease/3 that extends
  `locked_until`.
- If a heartbeat finds the job owned by someone else (lease lost or cancelled), the handler is
  cancelled. Every state change is conditional on `locked_by = :w`, so a worker that lost its
  lease cannot overwrite the new owner's state.
- Expired leases are returned to `retry`, or to `failed` once out of attempts.
- Handler failures back off exponentially (5 s × 2^(attempt-1), capped at 10 min) until
  `max_attempts`. `PermanentJobError` fails at once.
- On shutdown, running jobs get 20 s to finish. Unfinished ones are cancelled and their leases
  lapse, so another worker resumes them.
- `dedupe_key` has a partial unique index over active jobs: there is at most one queued, retrying
  or running job per key (one per evaluation run, one per recurring kind).

Recurring jobs are enqueued by every worker's housekeeping tick (every 5 s), with no leader.
`INSERT ... SELECT ... WHERE NOT EXISTS (active job, or one finished within the interval)`, plus
the dedupe index, ensures at most one runs per interval:

| Job | Interval |
|---|---|
| `budget.reap` | 30 s (`BUDGET_REAPER_INTERVAL_S`) |
| `budget.reconcile` | 5 min (`BUDGET_RECONCILE_INTERVAL_S`) |
| `cache.purge_expired` | 10 min (`CACHE_PURGE_INTERVAL_S`) |
| `experiments.complete_expired` | 60 s (`EXPERIMENT_EXPIRY_INTERVAL_S`) |
| `retention.purge` | 1 h (`RETENTION_PURGE_INTERVAL_S`) |

## 14. Security details

| Concern | Mechanism |
|---|---|
| API keys | `mm_<env>_<8-char prefix>_<32 bytes base62>`. DB stores `prefix` (unique index) and `HMAC-SHA256(pepper, key)`; constant-time compare. |
| Passwords | argon2id (argon2-cffi defaults). |
| JWT | HS256 with a rotating secret list (`kid`); 15 min access token; refresh tokens are random, stored hashed, rotated on use, with reuse detection that revokes the family. |
| RBAC | `require_role(org_id, min_role)` dependency; role order `viewer < developer < admin < owner`. API keys have scopes: `chat`, `models:read`, `usage:read`. |
| Request limits | Body cap (default 1 MiB, also at Nginx); message count and length caps; `max_tokens` cap per model. |
| SSRF | Custom provider base URLs (planned OpenAI-compatible endpoints) are resolved and checked against private, loopback and link-local ranges unless `ALLOW_PRIVATE_PROVIDER_HOSTS=true` (needed for local Ollama/vLLM). Redirects are disabled on provider clients. |
| Redaction | A structlog processor drops or masks keys matching `authorization|api[-_]?key|password|secret|token`. Prompt text is never logged; payload storage is a separate, opt-in table. |
| Model output | Treated as data. The gateway never executes or acts on output. Tool calls are returned to the client, never executed server-side. |
| Audit log | Every admin mutation is logged with actor, org, action, target, a redacted diff, IP and user agent. |
