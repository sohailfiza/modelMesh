# Security Architecture

_Last updated: 2026-12-22 (Phase 9). This document describes the implemented controls. Planned
items are marked ⏳._

## Threat model in brief

| Asset | Main threats | Primary controls |
|---|---|---|
| Provider credentials | Leak through API responses, logs, traces or the dashboard | Env/secret-file only; never serialized; redaction; provider config API reports presence only |
| Client API keys | Theft from the database or logs; brute force | HMAC-SHA256 with a server pepper; shown once; redaction; prefix lookup + constant-time compare |
| Tenant data (requests, prompts, datasets, evaluations, budgets) | Cross-tenant reads or writes | Service-level `organization_id` scoping (404 on mismatch) **and** Postgres row-level security |
| Prompts and model outputs | Over-retention; leakage into logs and traces; prompt injection driving privileged actions | Not stored by default; opt-in payload logging with redaction and expiry; never in spans or logs; output treated as data |
| Admin accounts | Credential stuffing; session theft | argon2id; login throttling; short-lived JWT; HttpOnly SameSite=Strict refresh cookie with reuse detection |
| Budgets | Concurrent overspend | Atomic Redis reservations (Lua) settled against actual usage ([ADR-0005](adr/0005-budget-reservations.md)) |

## Authentication

### Client API keys (gateway, `/v1/*`)

- Format `mm_live_<8-char prefix>_<secret>` ([ADR-0007](adr/0007-api-key-format-and-hashing.md)).
  The plaintext is returned once, on creation, and never stored.
- Stored as `HMAC-SHA256(API_KEY_PEPPER, key)`. Lookup is by prefix (unique index), then a
  constant-time compare. A stolen database alone does not yield usable keys.
- Keys carry scopes (`chat`, `models:read`, `usage:read`), optional expiry, and revocation.
  Revocation deletes the Redis auth-cache entry immediately; archiving a project or deleting an
  organization takes effect within the cache TTL (`API_KEY_AUTH_CACHE_TTL_S`, default 30 s).

### Dashboard and admin API (`/admin/v1/*`)

- Passwords hashed with argon2id. Sign-up is off by default (`ALLOW_SIGNUP=false`); platform
  admins are created with the CLI.
- Login is throttled per (email, client IP) pair (`LOGIN_MAX_ATTEMPTS_PER_MINUTE`, default 10).
  If Redis is unavailable the throttle is skipped (logged and counted), not enforced.
- HS256 access JWT valid 15 minutes, held only in memory by the dashboard. `JWT_PREVIOUS_SECRET`
  allows secret rotation without logging everyone out.
- Refresh tokens: random, stored hashed, rotated on every use, in an `HttpOnly; Secure;
  SameSite=Strict` cookie scoped to `/admin/v1/auth`. Reusing a rotated token revokes the whole
  token family. Changing a password revokes all sessions.
- In `ENV=prod` the settings validator refuses to start with the development defaults or with
  `JWT_SECRET` or `API_KEY_PEPPER` shorter than 32 characters.

## Authorization

- Organization roles: `viewer < developer < admin < owner`, plus a platform-admin flag for global
  configuration (providers, models, pricing, platform routing policies).
- Every admin route declares its minimum role. Notable gates:
  - viewers can read analytics and request metadata but **not** stored prompt and response
    bodies (developer and above);
  - only owners grant or remove the owner role, and the last owner cannot be removed;
  - job error text on the System Health page is returned to platform admins only.
- The dashboard hides controls below the required role; the API enforces the role regardless.

## Tenant isolation

Two independent layers ([ADR-0010](adr/0010-tenant-isolation.md)):

1. **Application scoping.** Every service query on tenant data filters on the caller's
   `organization_id`. A resource of another organization returns 404, never 403, so existence is
   not disclosed. An integration suite exercises cross-tenant requests against every tenant
   resource, and a metadata test fails if a table with `organization_id` is not classified.
2. **Postgres row-level security** (migration `0008`). Requests scoped to an organization run
   their transaction as the `modelmesh_tenant` role with `modelmesh.org_id` set, both
   transaction-local (`set_config(..., true)`), so pooled connections cannot carry a scope into
   the next request.
   - 25 tenant tables: `organization_id = current org` for reads and writes.
   - Tables shared with platform rows (`routing_policies`, `limit_policies`, `audit_logs`,
     `jobs`): the tenant can read its own rows and platform rows (`organization_id IS NULL`), but
     write only its own.
   - `audit_logs` is append-only for the tenant role (no `UPDATE` or `DELETE`).
   - Tests show that an unfiltered query under a tenant scope returns only that tenant's rows,
     that writing another tenant's row fails, and (control) that the same query leaks with RLS
     off.

**Where RLS does not apply**, by design: platform-admin routes, the background worker
(evaluation runs, retention, cache purge), migrations, and the CLI. These run as the owning
database role and rely on application scoping. The gateway hot path applies RLS to the request
log and semantic-cache writes.

**Operating note.** Migration `0008` creates the `modelmesh_tenant` role (`NOLOGIN`) and grants it
to the migrating user, which needs `CREATEROLE` (or a superuser). On managed Postgres without
that privilege, create the role beforehand and grant it to the application user. Readiness
(`/ready` → `checks.tenant_rls`) fails if the role cannot be assumed. `DATABASE_TENANT_RLS=false`
disables the layer (not recommended).

## Secrets

- Provider keys, `JWT_SECRET`, `API_KEY_PEPPER` and the database URL come from environment
  variables (or Docker secrets mapped to them). They are `SecretStr` in settings, so accidental
  `repr` or logging prints `**********`.
- Provider credentials are never returned by any endpoint. The provider page shows only whether
  a credential is configured.
- Provider HTTP clients do not follow redirects, so a credential is never forwarded to an
  unexpected host.

## Logging, tracing and data retention

### Never logged

Provider keys, client API keys, passwords and authorization headers. A structlog processor
masks values by key name (`authorization`, `api_key`, `password`, `secret`, `cookie`,
`pepper`, `credential`, `token` but not token *counts*) and by value pattern (ModelMesh keys,
`sk-…` / `sk-ant-…`, `AIza…`, `Bearer …`) on every log line, including stdlib loggers.

### Prompts and responses

- Never written to logs or trace spans. A tracing test sends a unique canary string and API key
  and asserts that neither appears in any exported span attribute or event.
- **Not stored by default.** The request log keeps metadata only: model, tokens, cost, latency,
  status, routing decision.
- **Opt-in payload logging** per organization or project (`settings.payload_logging =
  {"enabled": true, "retention_days": N}`, project overrides organization). Stored bodies are
  passed through the same redaction, strings are truncated at 32,000 characters, and each row
  has an `expires_at` (default 30 days, 1–365). Only developers and above can read them.

### Retention

The worker's hourly `retention.purge` job:

- deletes expired payload rows;
- deletes requests older than the organization's `retention_days` (31–3650; unset = keep), with
  their attempts, usage records and payloads;
- deletes audit entries older than `audit_retention_days` (90–3650; unset = keep);
- writes a `retention.purge` audit entry and counts deleted rows in
  `mm_retention_rows_deleted_total`.

Retention is off unless configured, because silently deleting billing-relevant history is the
riskier default.

## Input handling

- Request body cap: 1 MiB at the API (`MAX_REQUEST_BODY_BYTES`), enforced from
  `Content-Length` and by counting streamed chunks. Nginx allows 12 MiB in front so the API's
  limit and error format apply.
- Pydantic v2 validation on every input, with `extra="forbid"` on admin and settings models;
  chat requests are capped at 2,048 messages, 16 stop sequences and bounded metadata keys, and
  `max_tokens` is checked against the model's output limit.
- Client-supplied `X-Request-ID` values are echoed only if they match a safe pattern.
- Organization settings are validated key by key; unknown keys are rejected.

## Client IP addresses

The client IP feeds login throttling and the audit log, so it must not be client-controlled.

- uvicorn runs with `--no-proxy-headers`; the application alone decides which address to use.
- By default (`TRUST_PROXY_HEADERS=false`) it is the TCP peer address.
- With `TRUST_PROXY_HEADERS=true`, it is the `X-Forwarded-For` entry appended by the outermost
  trusted proxy: `TRUSTED_PROXY_HOPS` places from the right (1 for nginx alone). Entries further
  left were sent by the client and are ignored.
- Enable it only when the API is reachable solely through those proxies. A client that can
  reach the API directly could otherwise send a forged single-entry header.

**Fixed in Phase 9.** The image previously ran uvicorn with `--forwarded-allow-ips "*"`, which
takes the **left-most** `X-Forwarded-For` entry, and the application's own fallback did the
same. Because nginx appends to the header rather than replacing it, a client could choose its
apparent IP on every request. That would let it bypass the per-(email, IP) login throttle and
forge audit-log IPs. Unit tests now cover forged entries and multi-proxy chains, and they fail
against the old logic.

## SSRF

There is no server-side fetch of client-supplied URLs:

- Provider base URLs come only from operator environment variables, not from tenants.
- Image URLs in chat messages are passed to the provider in its own format; the gateway does
  not download them.
- Evaluation datasets are uploaded as content (JSONL), not fetched from URLs.

⏳ When tenant-configurable OpenAI-compatible endpoints arrive (Ollama, vLLM), their URLs must
be resolved and rejected for private, loopback and link-local ranges unless explicitly allowed.

## Model output and prompt injection

- Model output is returned to the client as data. The gateway never executes it, follows links
  in it, or calls tools on its behalf (tool calling is not implemented).
- The LLM-as-a-judge evaluator parses the judge's reply into a fixed structure (a score within
  the rubric's range plus reasoning); a reply that does not parse is recorded as a parse
  failure with no score, and reports count those failures separately.
  Judge scores are labelled as model opinions in reports.
- Prompt templates are logic-free (`{{variable}}` substitution only,
  [ADR-0011](adr/0011-logic-free-prompt-templates.md)), so a template cannot run code.

## Availability and abuse controls

- Distributed rate limits (requests and tokens per minute, daily and monthly) at global,
  organization, project, API-key and end-user levels; concurrency limits; hard budgets.
- If Redis is down, rate limits fall back to a per-process limiter (fail-open, counted). Hard
  budgets fail **closed** (`503 budget_unavailable`) unless the organization sets
  `budget_fail_open`.
- If Postgres is down, requests that need it get a structured `503 database_unavailable` with
  `Retry-After`, without connection details. A failed request-log write does not fail the
  client's response; it is counted in `mm_request_log_failures_total` and the row is lost
  (there is no replay buffer).

## Dashboard (browser) controls

Served same-origin by nginx, so there is no CORS. Headers: a strict `Content-Security-Policy`
(`default-src 'self'`, no inline scripts, `frame-ancestors 'none'`), `X-Frame-Options: DENY`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`. `/metrics` is not proxied.

## Audit log

Every admin mutation records actor, organization, action, target, a redacted change set, IP and
user agent, in the same transaction as the change. Tenants cannot alter it (RLS) and can read
their own entries; retention is configurable.

## Dependency audit (2026-12-22)

| Tool | Scope | Result |
|---|---|---|
| `pip-audit` | Backend lockfile, all groups | 8 advisories, all in `orjson` 3.13.0 (PYSEC-2026-4403 to 4406: hash-collision key confusion in `loads`, out-of-bounds writes in the compact `dumps` serializer, use of a released `memoryview`). 3.13.0 is the latest release and no fixed version exists. **Resolved by removing `orjson`**: its three uses (log rendering, the 413 response body, the API-key auth cache) now use the standard library `json`. Nothing else depends on it. |
| `pip-audit` | Backend with the `semantic` extra | 1 advisory: `pillow` 13.0.0 (latest; no fixed version), CVE-2026-137940: a crafted mode-`I` TIFF run through an `ImageMath` divide or modulo by `-1` crashes the process. `pillow` is pulled in by `fastembed` for image embedding models. ModelMesh embeds text only and never decodes images, so the crash path is not reachable. **Accepted and tracked**; upgrade when a fix is released. |
| `npm audit` | Dashboard, all dependencies | 0 vulnerabilities |

Both audits run in CI (`audit` job) on every push and pull request, and weekly on a schedule so
new advisories surface without new commits:

- **pip-audit** over `uv export --frozen --all-extras` (hashed, so pip-audit does not resolve
  anything itself), covering the optional `semantic` extra and dev tools.
- **npm audit**: any advisory in production dependencies fails the build; build and test tooling
  fails at high severity and above.

**Ignored advisories** are listed in the workflow with a one-line reason, and each one must be
justified in the table above. Today that is only `CVE-2026-137940` (pillow). Remove the ignore
as soon as a fixed release exists, or if image decoding is ever introduced.

## Known gaps

- ⏳ No MFA or SSO for the dashboard.
- ⏳ No per-tenant encryption keys for stored payloads; they rely on database-level encryption
  at rest, which is a deployment choice.
- ⏳ BYOK (tenant-supplied provider keys) is not implemented, so there is no tenant secret
  storage to protect yet.
- The worker and platform-admin paths are not covered by RLS (see above).
- No third-party penetration test has been done.
