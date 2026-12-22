# Development Guide

## Prerequisites

| Tool | Version | Notes |
|---|---|---|
| Docker + Compose v2 | recent | On WSL2, enable Docker Desktop's WSL integration for your distro |
| [uv](https://docs.astral.sh/uv/) | ≥ 0.5 | Installs and pins Python 3.12 for the backend; system Python can stay as it is |
| make | any | Optional; every target is a thin wrapper around the commands shown |
| Node.js | 22 | Only for dashboard development outside Docker (`frontend/`) |

## First run

```bash
cp .env.example .env          # optional: adjust host ports and secrets
make up                       # builds images, starts postgres + redis, runs migrations, starts API, worker, dashboard
docker compose exec -e MODELMESH_ADMIN_PASSWORD='choose-a-long-password' \
    api python -m app.cli create-admin --email you@example.com --org-name "My Org"
curl localhost:8000/ready     # {"status":"ready",...}
```

The interactive API docs are at http://localhost:8000/docs. They are disabled when `ENV=prod`.

### Default host ports

| Service | Host port | Variable |
|---|---|---|
| Postgres | 5432 | `POSTGRES_HOST_PORT` |
| Redis | **6380** | `REDIS_HOST_PORT` (not 6379, so it doesn't clash with a locally installed Redis) |
| API | 8000 | `API_HOST_PORT` |
| Dashboard (nginx) | 3000 | `DASHBOARD_HOST_PORT` |

All ports bind to `127.0.0.1` only.

## Backend loop (API running on the host)

```bash
make install                  # uv sync (creates backend/.venv with Python 3.12)
make infra                    # postgres + redis only
make migrate                  # alembic upgrade head against DATABASE_URL
make dev                      # uvicorn with --reload on :8000
make worker                   # job worker: evaluation runs and recurring maintenance
```

Evaluation runs stay `queued` until a worker is running. `python -m app.cli worker --once`
processes the jobs that are ready and exits, which is handy when debugging a handler.

The settings defaults (`localhost:5432` for Postgres, `localhost:6380` for Redis) match the
Compose ports. If you changed the host ports, set `DATABASE_URL` and `REDIS_URL` in
`backend/.env`.

## Dashboard loop

```bash
make fe-install               # npm ci in frontend/
make fe-dev                   # Vite on http://localhost:5173, proxying /admin, /v1, /health, /ready to :8000
make fe-check                 # typecheck (tsc -b), lint (oxlint), tests (vitest)
make fe-build                 # production bundle in frontend/dist
```

Set `MODELMESH_API_URL` to point the dev proxy at another API. The API must allow the refresh
cookie over plain HTTP in development: `REFRESH_COOKIE_SECURE=false` (the Compose default).
Frontend tests mock `fetch`, so they need no backend. See [DASHBOARD.md](DASHBOARD.md).

## Tests

```bash
make infra                    # integration tests need postgres + redis
make test                     # unit + integration
make test-unit                # unit only; no services needed
make check                    # lint + mypy + tests, i.e. what CI runs
```

- **Test database.** `modelmesh_test` is created by `infra/postgres/init/01-test-db.sql` when the
  Postgres volume is first initialized. If your volume predates that script, run
  `docker compose exec postgres createdb -U modelmesh modelmesh_test`.
- **Reset per run.** At the start of each test session, the test database's `public` schema is
  dropped and re-migrated. Tables are truncated after each test.
- **Redis isolation.** Redis keys written by tests use a random per-run prefix and are deleted
  after each test. The tests never flush a Redis database.
- **Overriding targets.** Set `TEST_DATABASE_URL` and `TEST_REDIS_URL` to point at other instances.
- **Test markers.**
  - `integration`: applied automatically to `tests/integration/*`.
  - `live`: real provider calls. These are excluded by default, need API keys and are billed.
  - `embeddings`: downloads and runs the local FastEmbed model (~130 MB, free). Excluded by
    default.

See [TESTING.md](TESTING.md) for what each suite covers.

## Benchmarks

```bash
make up    # the benchmark talks to the running stack
MODELMESH_ADMIN_EMAIL=you@example.com MODELMESH_ADMIN_PASSWORD=... \
  uv run --project backend python benchmarks/gateway_bench.py [--quick] [--only overhead]
uv run --project backend python benchmarks/analytics_bench.py --rows 500000 --drop
```

Results are written to `benchmarks/results/` (git-ignored). Laptop numbers are noisy: compare
runs on the same machine, repeat before drawing conclusions, and record only measured figures in
[BENCHMARKS.md](BENCHMARKS.md).

## Migrations

```bash
cd backend
uv run alembic revision --autogenerate -m "describe change"   # needs a migrated DB at head
# review the generated file and fix anything autogenerate cannot express
uv run alembic upgrade head
```

`tests/integration/test_migrations.py` fails if the ORM models and migrations drift apart. It also
checks that the full downgrade and upgrade cycle works.

## Conventions

- Routers in `app/api/` only parse input, resolve auth, call one service and shape the response.
  Business rules live in services.
- Services commit explicitly (see LLD §2.3). Every admin mutation writes an `audit_logs` row in the
  same transaction.
- Tenant-owned queries always filter on `organization_id`. Other tenants' resources return 404,
  never 403.
- Never log secrets or prompt text. The redaction processor is a safety net, not a licence.
- Ruff (lint and format) and strict MyPy must pass, both for `app/` and for `tests/`.
- A new tenant-owned table needs `organization_id`, an entry in `TENANT_SCOPED_TABLES` (a test
  enforces this) **and** an RLS policy in its migration (see migration `0008`).
- A new setting that Compose should pass through goes into `x-backend-env` in
  `docker-compose.yml` and into `.env.example` with a comment.

## Troubleshooting

More in [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

| Symptom | Fix |
|---|---|
| `docker: command not found` in WSL | Docker Desktop → Settings → Resources → WSL Integration → enable your distro; then `wsl --shutdown` |
| Port already allocated | Change `*_HOST_PORT` in `.env` |
| `/ready` → `migrations: behind` | `make migrate`, or `docker compose run --rm migrate` |
| Tests fail with `database "modelmesh_test" does not exist` | See the note about the test database under *Tests* |
| Login returns 429 | The login throttle allows 10 attempts per minute per email and IP; wait 60 s |
