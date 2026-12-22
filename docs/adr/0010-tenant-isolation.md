# ADR-0010: Application-level tenant scoping, with Postgres RLS as defense in depth

**Status:** Accepted (2026-12-22). Amended at Phase 9 (2026-12-22): RLS implemented.

## Context
Cross-tenant data exposure is the most serious failure mode for this platform. Postgres RLS gives
strong guarantees, but it requires per-transaction settings and careful handling of pooled
connections and of admin and cross-tenant jobs.

## Decision
- **Primary control (Phase 1):** enforce scoping in the service layer. Tenant tables carry
  `organization_id`, scoped queries apply it, and another tenant's resources return 404.
- **Tests:** a cross-tenant suite hits every admin endpoint as another organization's user, and a
  metadata test fails when a table with `organization_id` is not classified as tenant-scoped.
- **Defense in depth (Phase 9, migration `0008`):** row-level security on 25 tenant tables.
  - A `NOLOGIN` role `modelmesh_tenant` is granted to the application user.
  - Each tenant-scoped transaction runs `set_config('role', 'modelmesh_tenant', true)` and
    `set_config('modelmesh.org_id', <org>, true)` from a session `after_begin` hook. Both are
    transaction-local, so a pooled connection never carries a scope into the next transaction.
  - Policies: `organization_id = current org` for tenant tables; own-or-platform (`NULL`) reads
    and own-only writes for `routing_policies`, `limit_policies`, `audit_logs` and `jobs`;
    `organizations` by `id`; the tenant role cannot update or delete `audit_logs`.
  - Scoped paths: admin routes for one organization, the gateway's request-log writes, and the
    semantic cache store.

## Not scoped by RLS
Platform-admin routes, the worker (evaluation runs, maintenance, retention), migrations and the
CLI run as the owning role and rely on application scoping. Scoping these would need a
per-job or per-organization session and is not done.

## Consequences
- **+** A missed application filter on a scoped path returns only the caller's rows instead of
  leaking (shown by a test that disables RLS and observes the leak).
- **+** Pool-safe without `DISCARD ALL` or connection pinning.
- **−** The migrating user needs `CREATEROLE`, or the role must be created beforehand (managed
  Postgres). `/ready` fails if the role cannot be assumed.
- **−** Two layers to keep consistent: new tenant tables need both a service filter and a
  policy (the classification test catches the missing classification, not a missing policy).

## Alternatives considered
- **RLS only:** too easy to bypass accidentally in admin and worker code paths, and errors
  surface as empty results rather than 404s.
- **Schema or database per tenant:** strong isolation but heavy migrations and pooling cost for
  many small tenants.
