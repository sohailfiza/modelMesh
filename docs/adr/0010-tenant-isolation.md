# ADR-0010: Application-level tenant scoping; RLS deferred

**Status:** Accepted (2026-12-22)

## Context
Cross-tenant data exposure is the most serious failure mode for this platform. Postgres RLS gives
strong guarantees, but it requires a per-transaction `SET LOCAL` and careful handling of pooled
connections and admin or cross-tenant jobs.

## Decision
- **Phase 1:** enforce scoping in the repository layer. Tenant tables require `organization_id`,
  scoped query helpers apply it, and other tenants' resources return 404.
- **Tests:** a cross-tenant test suite hits every admin endpoint as another org's user, and a
  metadata test ensures every tenant table has `organization_id`.
- **Phase 9 (planned):** enable RLS policies as defense in depth.

## Consequences
- **+** Simple, testable, pool-friendly.
- **−** A missed filter is a bug rather than a database error until RLS lands. The test suite is
  the control.
