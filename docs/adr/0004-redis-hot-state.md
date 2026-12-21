# ADR-0004: Redis for hot state, Postgres as source of truth

**Status:** Accepted (2026-12-22)

## Context
Rate limits, concurrency leases, budget counters and circuit-breaker state change on every request
and must be shared across gateway replicas with atomic read-modify-write semantics. Doing this in
Postgres would put row-lock contention on the hot path.

## Decision
- Redis holds ephemeral, high-frequency state. All multi-key checks are single Lua scripts, so
  they are atomic.
- Postgres holds every business record.
- Budget spend in Redis is a **cache** that the worker reconciles every 5 minutes from
  `usage_records`.
- Failure modes are explicit and configurable per org (HLD §6.2):
  - rate limits fail **open** to a per-process limiter
  - hard budgets fail **closed**
  - the cache is bypassed
  - breakers fall back to in-process state

## Consequences
- **+** Predictable hot-path latency: two Redis round trips for admission and settlement.
- **+** A Redis data loss is recoverable, because reconciliation rebuilds the budget counters.
- **−** Between reconciliations, Redis and Postgres can disagree. The drift is bounded by
  in-flight requests and is reported as the `mm_budget_reconcile_drift_usd` metric.
- **−** Redis is single-instance in Compose. Production should use a managed Redis or Sentinel,
  as documented.
