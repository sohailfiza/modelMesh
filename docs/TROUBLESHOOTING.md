# Troubleshooting

_Last updated: 2026-12-22._ Problems actually hit while building and running ModelMesh, plus the
expected failure responses. Start with `curl localhost:8000/ready`: its `checks` object names
the failing dependency.

## Environment and startup

| Symptom | Cause | Fix |
|---|---|---|
| `The command 'docker' could not be found in this WSL 2 distro` | Docker Desktop's WSL integration is off for this distro, or Docker Desktop is not running | Start Docker Desktop; Settings → Resources → WSL Integration → enable the distro; `wsl --shutdown` and reopen |
| `docker.exe ... failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine` | The Docker Desktop engine stopped (or is restarting) | Start Docker Desktop and wait for "Engine running"; then `make up` |
| Port already allocated | Another service on the host port (a local Redis on 6379 is why Compose uses **6380**) | Change the `*_HOST_PORT` variables in `.env` |
| `api` / `worker` shown as `unhealthy` | The healthcheck (`/health`, worker `:9101/metrics`) timed out. Seen when Docker Desktop's VM was under memory pressure on an 8 GB host | `docker compose logs api worker`; restart the stack; give Docker Desktop more memory |
| `/ready` → `migrations: behind` | Code is newer than the database schema | `make migrate` or `docker compose run --rm migrate` |
| `/ready` → `tenant_rls: error` | The `modelmesh_tenant` role is missing or not granted to the application user | Run migration `0008` as a user with `CREATEROLE`, or create the role and `GRANT modelmesh_tenant TO <app user>` ([SECURITY.md](SECURITY.md#tenant-isolation)) |
| `/ready` shows `semantic_cache.embedder: loading` | First start is downloading the ~130 MB embedding model | Wait; exact caching and all requests work meanwhile |
| API refuses to start: `jwt_secret must be set ... in prod` | `ENV=prod` with default or short secrets | Set random `JWT_SECRET` and `API_KEY_PEPPER` of at least 32 characters |

## Tests

| Symptom | Cause | Fix |
|---|---|---|
| Integration tests hang or time out | Postgres or Redis unreachable (for example Docker stopped mid-run): connection attempts wait for their timeout on every test | `make infra`, check `docker compose ps`; run `make test-unit` meanwhile (no services needed) |
| `database "modelmesh_test" does not exist` | Test database not created | See *Tests* in [DEVELOPMENT_GUIDE.md](DEVELOPMENT_GUIDE.md) |
| mypy: `Cannot find implementation or library stub for module named "fastembed"` | Older checkout without the mypy override; the `semantic` extra is optional | Pull, or `uv sync --extra semantic` |
| Tests touch your own Redis | They never should: tests use `TEST_REDIS_URL` (Compose Redis, db 15) with a per-run key prefix | Check `TEST_REDIS_URL` |

## CI

| Symptom | Cause | Fix |
|---|---|---|
| `audit` job fails on a commit that changed no dependencies | A new advisory was published for a locked dependency | Upgrade it (`uv lock --upgrade-package <name>`, `npm update <name>`). If no fix exists and the code path is unreachable, add `--ignore-vuln <id>` in `ci.yml` with a reason **and** a row in SECURITY.md |
| Weekly scheduled run stopped appearing | GitHub disables scheduled workflows after 60 days without repository activity | Re-enable it on the Actions tab |

## Gateway responses

| Response | Meaning | What to do |
|---|---|---|
| `401 invalid_api_key` / `api_key_expired` | Unknown, revoked or expired key, or archived project | Create a new key; keys are shown only once |
| `429 rpm_exceeded`, `tpm_exceeded`, `concurrency_exceeded`, `daily_tokens_exceeded`, `monthly_tokens_exceeded` | A limit at some scope was reached (`Retry-After` set) | Wait, or raise the limit; the message names the scope and limit |
| `429 provider_rate_limited` | The provider rate-limited every eligible candidate after retries | Check the provider's quota; add fallback models |
| `402 budget_exceeded` | A hard budget would be exceeded by this request's worst-case cost | Raise the budget, or lower `max_tokens` (the reservation uses it) |
| `503 budget_unavailable` | Redis is down and the organization has a hard budget (fails closed) | Restore Redis, or set `budget_fail_open` on the organization if acceptable |
| `503 database_unavailable` | Postgres unreachable (`Retry-After: 5`) | Restore Postgres; `/ready` shows it |
| `503 no_eligible_model` | No candidate passed routing (policy, capabilities, `max_tokens_too_large`, cost or latency caps), or every candidate's circuit is open | The message and routing explanation say which; the System Health page shows breaker state, and breakers probe again after their recovery timeout |
| `502 all_candidates_failed` / `504 deadline_exceeded` | Every attempt failed, or the request deadline passed | Look at the attempts in the request log detail |

Each error body includes `request_id`; search the logs or the dashboard's request log for it.

## Dashboard

| Symptom | Cause | Fix |
|---|---|---|
| Signed out on every reload over plain HTTP | `REFRESH_COOKIE_SECURE=true` on a non-HTTPS origin: the browser drops the cookie | Use HTTPS, or `REFRESH_COOKIE_SECURE=false` for local HTTP only |
| Cache hit rate shows "no lookups" | Requests used a sampling temperature; only deterministic requests (`temperature: 0`) are cached | Expected; see the cache rules in [LLD.md](LLD.md) |
| "Prompt and response" missing in request detail | Payload logging is off by default, the payload expired, or your role is viewer | Enable `payload_logging` for the organization or project (developer role or above to read) |
| Experiment shows no winner | Not enough samples per arm, or no significant difference | Expected; the API declares a winner only when its checks pass |

## Observability

| Symptom | Cause | Fix |
|---|---|---|
| No traces in Jaeger | `OTEL_EXPORTER_OTLP_ENDPOINT` unset, or set to `localhost` inside a container | In Compose use `http://jaeger:4318` and start the `observability` profile |
| Jaeger API `/api/traces` returns 404 | Jaeger v2 serves the query API at `/api/v3/traces` | `curl 'localhost:16686/api/v3/traces?query.service_name=modelmesh-api&...'`, or use the UI |
| Prometheus target `modelmesh-worker` down | Worker not running, or `WORKER_METRICS_PORT=0` | Start the worker; keep the port at 9101 |
| `RequestLogWritesFailing` alert | Request rows could not be written (responses were still served; those rows are lost) | Check Postgres health and pool exhaustion (`DATABASE_POOL_SIZE`) |
