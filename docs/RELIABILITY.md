# Reliability Architecture

Status: **Implemented** (Phase 3): retries, circuit breakers, fallback, deadlines, idempotency and
stream-safe failover. Budget-aware fallback (re-reserving budget for a pricier fallback) arrives
with budgets in Phase 4.

## 1. Attempt loop

`ReliableExecutor` (`app/reliability/executor.py`) runs one loop over the candidates in the
routing decision. The same loop serves non-streaming calls and stream starts.

```mermaid
flowchart TD
    S[next candidate] --> F{previous error fallback-eligible?}
    F -- no --> X[fail: not_fallback_eligible]
    F -- yes --> C{context-length error and<br/>candidate's window not larger?}
    C -- yes --> S
    C -- no --> B{breaker.allow?}
    B -- no --> R1[record skipped_circuit_open] --> S
    B -- yes --> A[attempt with per-attempt timeout]
    A -- success --> OK[record success, breaker ok, stats]
    A -- ProviderError --> E[record attempt, breaker fail if health error]
    E --> RT{retryable, attempts left,<br/>delay fits deadline?}
    RT -- yes --> SL[sleep backoff] --> A
    RT -- no --> S
    S -- none left --> Z[fail: all_failed / circuit_open]
```

| Control | Default | Setting |
|---|---|---|
| Attempts per candidate | 2 | `RETRY_MAX_ATTEMPTS_PER_CANDIDATE` (a policy may raise it to 5) |
| Total attempts per request | 4 | `RETRY_MAX_TOTAL_ATTEMPTS` (policies may lower it, never raise it) |
| Backoff | `uniform(0, min(4 s, 0.25 s · 2^(n-1)))` (full jitter) | `RETRY_BASE_DELAY_S`, `RETRY_MAX_DELAY_S` |
| Retry-After | used as the minimum delay; if longer than 10 s, move to the next candidate | `RETRY_MAX_RETRY_AFTER_S` |
| Request deadline | 120 s (300 s for streams) | `REQUEST_DEADLINE_S`, `STREAM_DEADLINE_S` |
| Per-attempt timeout | `min(candidate timeout_s or PROVIDER_READ_TIMEOUT_S, time left)` | routing policy `timeout_s` |

Whether to retry and whether to fall back come from the error policy table in
`app/providers/errors.py`; see the [provider guide](PROVIDER_INTEGRATION.md#3-error-classification).
In short:

- Transient errors (`RATE_LIMITED`, `OVERLOADED`, `SERVER_ERROR`, `TIMEOUT`, `CONNECTION`,
  `INVALID_RESPONSE`) are retried and can fall back.
- `AUTHENTICATION`, `QUOTA_EXCEEDED` and `NOT_FOUND` move to another candidate without retrying.
- `CONTEXT_LENGTH` falls back only to a model with a larger context window.
- `INVALID_REQUEST` and `CONTENT_FILTER` are client-side outcomes. They are returned as they
  are, because retrying elsewhere would only spend money.

**Non-idempotent operations.** Chat completions have no side effects at the provider, but a
retried call may be billed twice. This is limited by the attempt caps. Read timeouts are marked
`possibly_billed=true` on the attempt record so cost reports can show the uncertainty.

## 2. Circuit breaker

`app/reliability/breaker.py`, keyed by `provider/model`.

```mermaid
stateDiagram-v2
    [*] --> CLOSED
    CLOSED --> OPEN: calls >= min_calls AND failure rate >= threshold (sliding window)
    OPEN --> HALF_OPEN: recovery timeout elapsed
    HALF_OPEN --> CLOSED: N probe successes
    HALF_OPEN --> OPEN: any probe failure (timeout doubles, capped)
```

| Parameter | Default | Setting |
|---|---|---|
| Sliding window | 60 s (6 buckets) | `BREAKER_WINDOW_S` |
| Minimum calls in window | 10 | `BREAKER_MIN_CALLS` |
| Failure-rate threshold | 50 % | `BREAKER_FAILURE_RATE` |
| Recovery timeout | 30 s, doubling to 300 s | `BREAKER_RECOVERY_S`, `BREAKER_MAX_RECOVERY_S` |
| Concurrent half-open probes | 3 | `BREAKER_HALF_OPEN_MAX_PROBES` |
| Successes to close | 2 | `BREAKER_HALF_OPEN_SUCCESSES` |

- **Distributed.** State is one Redis hash per key, and every transition is a single Lua script,
  so replicas agree on state and the probe limit holds across replicas (tested with 5 replicas
  racing).
- **Degrades safely.** If Redis errors, the breaker runs the same algorithm in-process. Protection
  becomes per-replica instead of disappearing.
- **Probe hygiene.** A probe that ends in a client error is *released* without counting either
  way. A probe whose process died is reclaimed after one recovery period.
- **Routing integration.** The router skips open circuits (`circuit_open` rejection), reading a
  1 s local mirror of the state, so routing adds no Redis round trip in the common case.
- **Metrics:** `mm_circuit_state{key}` (0 closed, 1 half-open, 2 open) and
  `mm_circuit_transitions_total{key,from_state,to_state}`.

## 3. Streaming

A stream counts as *started* when the first provider event arrives. Until then, the stream is
inside the attempt loop and can be retried or fall back; nothing has been sent to the client. A
failure before the first event produces a normal JSON error with the proper HTTP status.

After the first event:

- **A provider failure mid-stream** sends one `data: {"error": {...}}` event and closes the
  stream, with no `[DONE]`. There is no fallback, since the client already has partial output.
  The attempt is recorded as `error` with `possibly_billed=true`, and the breaker counts the
  failure.
- **Heartbeat:** `: ping` comments go out every 15 s (`STREAM_HEARTBEAT_S`) while waiting for the
  provider, so idle proxies keep the connection open.
- **Deadline:** the stream deadline sends a `deadline_exceeded` error event.
- **Client disconnect:** the upstream stream is closed and the request is logged as
  `cancelled` (499). Tokens already received are still accounted. Cleanup runs in a shielded
  cancel scope so the bookkeeping survives cancellation.

## 4. Idempotency (duplicate requests)

Send `Idempotency-Key` with a non-streaming request:

| Situation | Result |
|---|---|
| First request | Claims the key (Redis `SET NX`, 10 min lock) and runs |
| Duplicate while the first is running | `409 idempotency_in_progress` |
| Duplicate after success (24 h) | Stored response replayed with `X-ModelMesh-Idempotent-Replay: true`; no new usage |
| Same key, different body | `422 idempotency_key_reused` |
| First request failed | Key released; the client may retry with the same key |
| Streaming request with a key | `400 idempotency_not_supported` |
| Redis unavailable | `503 idempotency_unavailable`: the guarantee cannot be kept, so the gateway refuses instead of running the request twice |

Keys are scoped to the organization and hashed before use as Redis keys.

## 5. Failure behavior summary

| Failure | Behavior | Test |
|---|---|---|
| Provider 5xx / overloaded | retry with backoff, then fallback | `test_alias_policy_falls_back_after_retries`, executor unit tests |
| Provider 429 | Retry-After honored; 429 to the client if nothing else succeeds | `test_rate_limit_honors_retry_after`, `test_provider_errors_map_to_client_errors` |
| Provider timeout | retry, then 504 `provider_timeout` | `test_provider_errors_map_to_client_errors` |
| Invalid provider response | retry, then 502 `provider_invalid_response` | same |
| Repeated failures | circuit opens; requests skip the model without calling it | `test_circuit_opens_and_requests_skip_the_model` |
| All candidates failed | 502 / 503 with a specific code | gateway tests |
| Deadline | 504 `deadline_exceeded` | `test_request_deadline` |
| Redis down | gateway keeps serving; breaker per process; stats unknown | `test_gateway_serves_requests_without_redis` |
| Mid-stream disconnect | error event, request logged `error`, partial tokens accounted | `test_mid_stream_failure_sends_error_event` |
| Duplicate request | idempotent replay / 409 | `test_idempotent_replay`, `test_idempotency_in_progress_and_failure_release` |
| Request-log DB write fails | response still served; `mm_request_log_failures_total` incremented | not yet covered by a test (planned in the Phase 9 failure suite) |
