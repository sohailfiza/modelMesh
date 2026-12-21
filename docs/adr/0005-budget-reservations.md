# ADR-0005: Budget reservation, settlement and release protocol

**Status:** Accepted (2026-12-22)

## Context
A naive budget check-then-charge lets N concurrent requests each see "budget remaining" and all
proceed. That can overspend by N times the request cost. Actual cost is only known after the
response.

## Decision
A two-phase protocol, implemented in Redis Lua (LLD §7.3):

1. **Reserve.** Before any provider call, reserve an upper-bound cost estimate:
   `est_input * in_price + max_output * out_price`, where `max_output` is `max_tokens` or the
   model's default cap. The reservation runs atomically across every applicable budget (org,
   project, key). It is denied if `spent + reserved + estimate > limit` on any hard budget.
2. **Adjust.** On fallback to a pricier model, re-reserve the difference. This can be denied, and
   a denial ends the fallback chain with `budget_exceeded`.
3. **Settle.** Remove the reservation and add the actual cost.
4. **Release.** On a failure with no billed usage, remove the reservation and add nothing.
5. **Expire.** The reaper releases reservations past their TTL (crash safety) and records them as
   `expired`.

Amounts are integer micro-USD in Redis and `NUMERIC` in Postgres.

## Consequences
- **+** Concurrent overspend is bounded by estimation error. Because the estimate is an upper
  bound, the typical outcome is a slight *under*-use near the limit, not overspend.
- **+** Every reservation outcome is persisted for audit.
- **−** Large `max_tokens` values reserve more headroom than they use, so requests may be denied
  near the limit even though they would have fit. The error message says so and suggests lowering
  `max_tokens`.
