# Cost Accounting, Rate Limits and Budgets

_Status: implemented in Phase 4 (2026-12-22). This guide covers how ModelMesh counts tokens,
prices them, records spend, and enforces rate limits and budgets._

Related: [ADR-0005](adr/0005-budget-reservations.md), [LLD §6–7](LLD.md), [API_DESIGN](API_DESIGN.md).

## 1. Request lifecycle

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Gateway
    participant L as Rate limiter (Redis Lua)
    participant B as Budgets (Redis Lua)
    participant P as Provider
    participant DB as Postgres
    C->>G: POST /v1/chat/completions
    G->>G: route (in memory)
    G->>L: admit: RPM, TPM, concurrency, daily/monthly tokens
    L-->>G: ok, or 429 + Retry-After
    loop each candidate (primary, then fallbacks)
        G->>B: reserve worst-case cost (first) / raise reservation (pricier fallback)
        B-->>G: ok, or skip the candidate (hard budget)
        G->>P: call (retries, circuit breaker)
    end
    G->>L: settle: actual tokens, release lease
    G->>B: settle: actual cost, thresholds crossed
    G->>DB: requests + attempts + usage_records + reservation + alerts (one transaction)
    G-->>C: response (+ X-ModelMesh-Budget-Warning)
```

## 2. Token counting

| Source | When | `usage_source` |
|---|---|---|
| Provider-reported usage | Every adapter parses the vendor's usage block, including cached reads, cache writes and (Gemini) thinking tokens | `provider` |
| Estimate | Provider sent no usage (e.g. a stream cut off mid-way), or an attempt failed after the request may have been billed | `estimated` |

The estimator (`billing/tokens.py`) is deliberately simple: `chars / 4` per text part, plus 4
tokens per message, 3 for the reply primer and 1000 per image. It is used for routing cost
filters, the TPM pre-charge, budget reservations, and fallback usage. *Deviation from the LLD:*
the design named `tiktoken` for OpenAI models. That is not used, because the estimate only needs
to be a reasonable upper-bound input to reservations, and actual usage replaces it at
settlement. Every analytics response reports how many requests used estimated usage
(`estimated_usage_requests`), so estimates are never passed off as measured.

## 3. Pricing registry

- `model_pricing` holds immutable, versioned rows per model. Each has input, output, cached-input
  and cache-write prices per million tokens, a currency, `effective_from` / `effective_to`, and
  provenance (`source_url`, `as_of`, `notes`).
- The gateway uses the **price in force** (`effective_from <= now < effective_to`). A scheduled
  price takes effect at its start time without a deploy.
- A new version closes the previous one. Backdating is refused; historical corrections go through
  recalculation (§6).
- Prices never appear in business logic. Cost comes from `billing/pricing.compute_cost` using the
  catalog snapshot, and every usage row stores the `pricing_id` it was costed with.

### Seeded prices

`python -m app.cli sync-catalog` inserts the seed catalog (`app/catalog/default_catalog.json`).

| Model | Input $/M | Output $/M | Cached read $/M | Cache write $/M | Source (as of 2026-12-22) |
|---|---|---|---|---|---|
| `openai/gpt-5.4-mini` | 0.75 | 4.50 | 0.75 ¹ | 0.75 | [OpenAI model page](https://developers.openai.com/api/docs/models/gpt-5.4-mini) |
| `anthropic/claude-haiku-5-5` | 0.10 | 0.50 | 0.01 | 0.125 ² | [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing) |
| `anthropic/claude-sonnet-5-6` | 2.00 | 10.00 | 0.10 | 2.50 ² | [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing) |
| `gemini/gemini-3.8-flash` v1 (until 2027-01-01) | 0.75 | 3.75 | 0.075 | 0.75 | [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing) |
| `gemini/gemini-3.8-flash` v2 (from 2027-01-01) | 1.50 | 7.50 | 0.15 | 1.50 | [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing) |
| `mock/*` | synthetic | synthetic | — | — | Not real prices; exist so routing and budgets can be tested |

1. The cached-input price was not confirmed on the as-of date, so cached reads are charged at the
   full input price. This over-estimates; add a verified price version to correct it.
2. 5-minute cache-write price. 1-hour cache writes cost more and are not modeled.

**Pricing the registry does not model** (each is recorded in the row's `notes`):
- **Tiered prompt pricing.** Claude Haiku 5.5 charges more above 100K prompt tokens. The catalog
  caps that model's context window at 100K so no request can reach the higher tier.
- **Gemini context-cache storage.** It is billed per token-hour, separate from requests.
- **Batch / flex tiers.**

Vendor prices change. Re-check them before relying on cost figures and correct them with a new
price version.

## 4. Usage records

One `usage_records` row per billed or possibly billed provider call:

- **The successful attempt:** provider-reported (or estimated) usage, priced with the price in
  force.
- **Failed attempts that may have been billed** (a timeout after the request was sent, or a
  stream error after output began): an estimated, input-only row. This errs toward over-counting,
  which is the safe direction for budgets.

`requests.cost_usd` is the sum of a request's usage rows. It is denormalized there so analytics
never need a join. Usage rows, the request row, its attempts, the budget reservation outcome and
any budget alerts are written in **one transaction** after the response is produced. If that
write fails, the client still gets its answer (the provider already produced it), and
`mm_request_log_failures_total` counts the loss.

## 5. Rate limits

Scopes: **global → organization → project → API key → end user**. A `limit_policies` row sets any
of `rpm`, `tpm`, `max_concurrent`, `daily_tokens` and `monthly_tokens` for a scope; NULL means
unlimited. Each scope has its own counters, so every applicable limit must pass.

| Limit | Algorithm | Charged with |
|---|---|---|
| RPM | Sliding window: current one-minute bucket plus the previous bucket weighted by its remaining share | 1 per request |
| TPM | Same window | `estimated input + max output` up front, corrected to actual at settlement |
| Concurrency | Sorted set of leases scored by expiry (10 min default), expired leases dropped first | lease held until the request finishes |
| Daily / monthly tokens | UTC calendar counters | estimate up front, corrected at settlement |

- **Atomicity.** One Lua script checks every applicable limit and then applies all of them. If
  any check fails, nothing is incremented: a request rejected at the project level never consumes
  organization quota (`test_redis_limiter_rpm_and_no_partial_increment`). 100 concurrent
  admissions against `rpm=25` admitted exactly 25 (`test_concurrent_admissions_never_exceed_the_limit`).
- **Rejections.** `429 rate_limit_error` with `rpm_exceeded`, `tpm_exceeded`,
  `concurrency_exceeded`, `daily_tokens_exceeded` or `monthly_tokens_exceeded`, plus
  `Retry-After`. A request whose estimate alone exceeds a limit gets no `Retry-After`, and the
  message asks for a lower `max_tokens`.
- **End users.** The `end_user` scope holds a per-end-user default (from the request's `user`
  field). The raw identifier is hashed before it is used in a Redis key.
- **Accuracy limit.** The weighted window approximates a true sliding window. Near a minute
  boundary it can admit a little more than the limit, at most the share of the previous bucket
  that has expired. The Phase 9 accuracy benchmark will measure this rather than assume it.
- **Redis outage.** The same algorithm runs in process (`MemoryLimitBackend`), so limits apply
  **per gateway replica** until Redis returns. This is logged and counted in
  `mm_dependency_errors_total{operation="rate_limit_admit"}`.

## 6. Budgets

A budget (`budget_allocations`) applies to an organization, project or API key over a `daily`,
`monthly` or `total` period (UTC). It has a USD limit, warning thresholds (default
0.5 / 0.8 / 0.9) and a hard or soft mode.

### Reservation protocol

| Step | What happens |
|---|---|
| Reserve | Before the first candidate is called: `estimate_max_cost(price, estimated input, max output)`, reserved atomically across every applicable budget. Denied if `spent + reserved + estimate > limit` on any **hard** budget. |
| Fallback | Before each later candidate the reservation is **raised** if that candidate's worst case is larger. A candidate that would exceed a hard budget is **skipped** (`request_attempts.outcome = skipped_budget`), so a cheaper fallback can still serve the request. Reservations never shrink before settlement, because a failed attempt may already have been billed. |
| Settle | Remove the reservation, add the actual cost (sum of usage rows), record each warning threshold crossed for the first time this period. |
| Release | Settle with zero cost when nothing was billed (`status = released`). |
| Expire | A reservation past its TTL (request deadline + 60 s grace) belongs to a worker that died. The reaper releases it and records `status = expired`. |

- **Units.** Amounts are integer micro-USD in Redis, so `HINCRBY` is exact, and `NUMERIC(20,10)` in
  Postgres. Conversion rounds **up**, so Redis can run up to one micro-USD per charge above the
  exact Postgres sum and never below it.
- **Overspend bound.** A request is admitted only if its worst case fits, and that worst case
  uses the full output allowance, so overspend needs a provider to bill beyond `max_tokens`. 50
  concurrent reservations of $0.10 against a $1.00 budget admitted exactly 10
  (`test_concurrent_reservations_never_overspend`). The cost: near the limit, a request with a
  large `max_tokens` can be refused even though its real cost would have fitted. The 402 message
  says so.
- **Unpriced models.** Without a price the cost cannot be bounded, so a model with no price is
  skipped whenever a hard budget applies.
- **Seeding and reconciliation.** A budget hash that is missing (new period, Redis restart) is
  seeded from `SUM(usage_records.cost_usd)` for the period before the first reservation.
  Reconciliation (default every 5 minutes) resets `spent` to that sum, so drift (failed settles,
  recalculations) is bounded. Both run in the API process's maintenance loop, or on demand with
  `python -m app.cli budgets-maintenance`.
- **Warnings.** When `spent / limit` is at or above a budget's lowest threshold at reservation
  time, the response carries `X-ModelMesh-Budget-Warning: project/monthly used=0.83`. Each
  threshold crossing is recorded once per period in `budget_alerts` and the audit log, and counted
  in `mm_budget_threshold_crossings_total`.
- **Redis outage.** For organizations with a hard budget the request fails with
  `503 budget_unavailable` (fail closed). An organization can opt into failing open with
  `organizations.settings.budget_fail_open = true`; requests then proceed unreserved. Soft budgets
  never block.

### Known gaps

- Reconciliation can briefly double-count a request that settles in Redis between the
  reconciliation's `SUM` and its write, until the next pass corrects it.
- Budget status (`GET .../budgets/{id}/status`) reads live Redis state. Without Redis it falls back
  to the Postgres sum and reports `reserved_usd: null`.

## 7. Analytics

Figures come only from persisted rows, and every response echoes its query window.

| Endpoint | Content |
|---|---|
| `GET /v1/usage` | The calling key's project. `group_by=day\|month\|model\|provider\|api_key`. Requires the `usage:read` scope. |
| `GET /admin/v1/orgs/{org}/analytics/overview` | Requests, successes, errors, cancellations, fallbacks, average and p95 latency, tokens, cost, cache hit rate (`null` until a cache records lookups), model distribution, provider availability (successful attempts / attempts) |
| `.../analytics/usage`, `.../analytics/cost` | Grouped by day, month, model, provider, project or API key: requests, success, tokens, cost, cost per successful request |
| `.../analytics/latency` | p50/p95/p99 latency, stream TTFT p50/p95 and gateway overhead p50/p95 per model (successful requests) |
| `.../requests`, `.../requests/{id}` | Request log with cursor pagination. Detail includes attempts, usage rows and the routing decision; never prompt or response text. |

Filters: `from`, `to` (default the last 30 days, at most 400), `project_id`, `provider`,
`model_id`, `api_key_id`.

## 8. Recalculation

`POST /admin/v1/pricing/recalculate {model_id, pricing_id, from, to}` (platform admin):

- Recomputes `usage_records.cost_usd` from stored token counts with the chosen price version. The
  row keeps its first original cost in `original_cost_usd`, and `pricing_id` and
  `recalculated_at` are updated.
- Refreshes `requests.cost_usd` for every affected request.
- Writes one audit entry with the old total, new total and delta.
- Runs synchronously, capped at 500,000 usage rows per call (the Phase 6 job queue will lift
  this). Budget counters pick up the corrected costs at the next reconciliation.

## 9. Metrics

| Metric | Meaning |
|---|---|
| `mm_tokens_total{provider,model,direction}` | Tokens processed |
| `mm_cost_usd_total{provider,model}` | Estimated spend from usage rows |
| `mm_rate_limit_rejections_total{scope,limit}` | 429s by scope and limit |
| `mm_budget_rejections_total{scope,period}` | Candidates or requests denied by a hard budget |
| `mm_budget_threshold_crossings_total{scope,period,threshold}` | Warning thresholds crossed |
| `mm_budget_reservations_expired_total` | Reservations released by the reaper |
| `mm_dependency_errors_total{dependency="redis",operation=...}` | Limiter and budget Redis failures |

## 10. Configuration

| Setting | Default | Meaning |
|---|---|---|
| `RATE_LIMITS_ENABLED` | `true` | Global switch for limit enforcement |
| `LIMIT_CACHE_TTL_S` / `BUDGET_CACHE_TTL_S` | 5 | In-process cache of limit and budget rows (invalidated on admin writes) |
| `CONCURRENCY_LEASE_S` | 600 | Crash safeguard for concurrency leases |
| `BUDGET_RESERVATION_GRACE_S` | 60 | Added to the request deadline to form the reservation TTL |
| `MAINTENANCE_ENABLED` | `true` | Run the reaper and reconciliation loop in the API process |
| `BUDGET_REAPER_INTERVAL_S` / `BUDGET_RECONCILE_INTERVAL_S` | 30 / 300 | Maintenance cadence |
