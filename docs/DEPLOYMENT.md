# Deployment Guide

_Last updated: 2026-12-22 (Phase 9)._

ModelMesh ships as two images (API/worker and dashboard) plus Postgres 16 with pgvector and
Redis 7. Docker Compose is the supported way to run it. **No production deployment has been
done**; the production section below is a checklist derived from the design, not a record of a
deployment that was run.

## Components

```mermaid
flowchart LR
  U[Browser] --> D["dashboard (nginx :8080)<br/>SPA + proxy /admin /v1 /health /ready"]
  C[Client apps] --> D
  C -. direct, optional .-> A
  D --> A["api (uvicorn :8000)<br/>stateless, scale horizontally"]
  W["worker<br/>jobs: evaluations, maintenance, retention<br/>metrics :9101"]
  A --> P[(Postgres 16 + pgvector)]
  A --> R[(Redis 7)]
  W --> P
  W --> R
  A --> X[LLM providers]
  W --> X
  M["migrate (one-shot)<br/>alembic upgrade head + catalog sync"] --> P
```

| Service | Image | Notes |
|---|---|---|
| `migrate` | backend | Runs `alembic upgrade head` and syncs the model catalog, then exits. API and worker wait for it. |
| `api` | backend | `uvicorn` with one process per container. Stateless: all shared state is in Postgres and Redis. |
| `worker` | backend | `python -m app.cli worker`: the Postgres job queue (evaluation runs, budget and cache maintenance, experiment expiry, retention purge). Several workers can run; jobs are claimed with `SKIP LOCKED`. |
| `dashboard` | frontend | nginx serving the built SPA and proxying the API on the same origin. |
| `postgres` | `pgvector/pgvector:pg16` | Source of truth. |
| `redis` | `redis:7.4-alpine` | Rate limits, budget counters, breakers, caches. Persistence is off in Compose: losing Redis loses only short-lived state. |
| `jaeger`, `prometheus` | profile `observability` | Optional; see [OBSERVABILITY.md](OBSERVABILITY.md). |

## Local or single-host deployment (Compose)

```bash
cp .env.example .env          # set secrets (below)
make up                       # builds images, migrates, starts everything
docker compose exec -e MODELMESH_ADMIN_PASSWORD='a-long-password' \
    api python -m app.cli create-admin --email you@example.com --org-name "My Org"
curl localhost:8000/ready
```

- Ports bind to `127.0.0.1` only: API 8000, dashboard 3000, Postgres 5432, Redis 6380.
- The first API start downloads the local embedding model (about 130 MB) into the `embeddings`
  volume. Requests are served meanwhile; semantic caching waits for the model.
- Optional observability: `docker compose --profile observability up -d` and set
  `OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318`.

## Configuration

All configuration is environment variables (see `.env.example` for the full list with
comments). The ones that matter for any shared deployment:

| Variable | Required | Notes |
|---|---|---|
| `ENV` | yes | `prod` turns on the secret validator and disables the mock provider by default |
| `JWT_SECRET`, `API_KEY_PEPPER` | yes | Random, at least 32 characters. Changing the pepper invalidates every API key. Rotate the JWT secret with `JWT_PREVIOUS_SECRET`. |
| `DATABASE_URL`, `REDIS_URL` | yes | `postgresql+asyncpg://...`, `redis://...` |
| `REFRESH_COOKIE_SECURE` | yes (`true`) | Must be `true` behind HTTPS; Compose sets `false` for plain-HTTP localhost. |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` | optional | A provider is enabled only when its key is set. Real requests are billed by the vendor. |
| `DATABASE_POOL_SIZE` | tune | Per process (default 10). Total across all API and worker processes must stay below Postgres `max_connections`. |
| `TRUST_PROXY_HEADERS`, `TRUSTED_PROXY_HOPS` | tune | Only when the API is reachable solely through your proxies ([SECURITY.md](SECURITY.md#client-ip-addresses)). |
| `DATABASE_TENANT_RLS` | keep `true` | Needs the `modelmesh_tenant` role (created by migration `0008`). |
| `REQUEST_LOG_BACKGROUND` | keep `false` | See [BENCHMARKS.md](BENCHMARKS.md#background-request-log-writes-request_log_background). |
| `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_TRACES_SAMPLER(_ARG)` | optional | Trace export and sampling. |
| `MAX_REQUEST_BODY_BYTES` | optional | Default 1 MiB. |

Secrets should come from the platform's secret store (Docker or Kubernetes secrets, a cloud
secret manager) mapped to these variables, never from a committed file.

## Production checklist

Not executed; use it as a review list.

**Security**
- [ ] `ENV=prod`; strong `JWT_SECRET` and `API_KEY_PEPPER` from a secret store.
- [ ] TLS terminated at a load balancer or nginx; `REFRESH_COOKIE_SECURE=true`.
- [ ] The API and the dashboard reachable only through the proxy if `TRUST_PROXY_HEADERS=true`.
- [ ] `/metrics` (API) and port 9101 (worker) reachable only from the monitoring network.
- [ ] Postgres and Redis on a private network; Redis with a password or ACL.
- [ ] Signup stays off (`ALLOW_SIGNUP=false`); admins created with the CLI.

**Database**
- [ ] The migrating user can create roles, or `modelmesh_tenant` exists beforehand and is
  granted to the application user ([SECURITY.md](SECURITY.md#tenant-isolation)).
- [ ] Run migrations as a separate step before rolling out new API and worker versions
  (the `migrate` service does this in Compose).
- [ ] Automated backups and a tested restore; encryption at rest per the provider.
- [ ] Retention configured per organization if prompts are stored or history should expire.

**Capacity**
- [ ] Several API replicas behind the load balancer. One process handled about 110–120
  requests/s with mock providers on a laptop; measure on the target hardware.
- [ ] At least one worker; more for heavy evaluation workloads.
- [ ] Pool sizes × processes < `max_connections`, or put PgBouncer (transaction mode) in front.

**Operations**
- [ ] Prometheus scraping both targets with `infra/prometheus/alerts.yml`; Alertmanager routing.
- [ ] Trace export with sampling set for the traffic level.
- [ ] Log shipping from stdout (JSON).
- [ ] Readiness probe on `/ready`, liveness on `/health`.

## Upgrades

1. Back up Postgres.
2. Run `alembic upgrade head` (the `migrate` image command) with the new image.
3. Roll the API and worker. Old and new processes run side by side during a rolling update,
   so a migration must not break the previous version: add first, remove in a later release.
   Zero-downtime upgrades have not been tested.
4. `alembic downgrade` exists for every migration and is exercised by the migration test, but
   downgrades that drop tables lose their data; restore from backup instead when in doubt.

## Scaling notes

- **API**: stateless; scale out. Rate limits, budgets, breakers and caches are already shared
  through Redis, so replicas agree.
- **Worker**: scale out; jobs are claimed with `SELECT ... FOR UPDATE SKIP LOCKED` and leases.
- **Postgres**: the request log is the write-heavy table (one row per request plus attempts and
  usage). Dashboard aggregates read raw rows; very large tenants need rollups
  ([ROADMAP.md](ROADMAP.md)).
- **Redis**: about 8 round trips per gateway request; a single primary is enough for the
  measured load. Losing Redis degrades to the behaviour in [HLD §6.2](HLD.md).

## Not provided

- Kubernetes manifests or Helm charts.
- Terraform or any cloud-specific deployment.
- Managed TLS certificates.
- A tested backup and restore procedure.
