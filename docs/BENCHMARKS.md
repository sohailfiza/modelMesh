# Benchmarks

_Measured 2026-12-22. Every number here comes from a script in `benchmarks/` and its saved JSON
output. Nothing is estimated or extrapolated._

## What these numbers are, and what they are not

- **They are**: gateway cost and behaviour on one developer laptop, with **mock providers**, a
  single API process, and the client on the same host.
- **They are not**: production capacity, end-to-end LLM latency, or a comparison with any other
  product. Real provider latency (hundreds of ms to tens of seconds) dominates real requests;
  these runs remove it on purpose so the gateway's own cost is visible.
- No paid provider was called. No result was run in CI.

## Environment

| | |
|---|---|
| Host | Intel i5-11400H (6 cores / 12 threads), 8 GB RAM, Windows 11 + WSL2 (kernel 6.6) |
| Containers | Docker Desktop; Postgres 16 (pgvector image), Redis 7.4 |
| API | **1 uvicorn worker process**, Python 3.12.15, `DATABASE_POOL_SIZE=10` |
| Settings | `REQUEST_LOG_BACKGROUND=false` (default), OTLP export **off**, Prometheus metrics on |
| Client | `httpx.AsyncClient` on the same host, loopback through Docker's port forward |

Laptop and WSL2 noise is real: repeated runs of the same scenario differed by up to about 20 %
in p50 and throughput, and more at p99. Treat single numbers as indicative.

## How to reproduce

```bash
make up                                     # API, worker, Postgres, Redis
docker compose exec -e MODELMESH_ADMIN_PASSWORD='a-long-password' \
    api python -m app.cli create-admin --email you@example.com --org-name "Bench admin"
MODELMESH_ADMIN_EMAIL=you@example.com MODELMESH_ADMIN_PASSWORD=... \
  uv run --project backend python benchmarks/gateway_bench.py          # ~2 minutes
uv run --project backend python benchmarks/analytics_bench.py --rows 500000 --drop
```

`gateway_bench.py` creates its own `bench-<timestamp>-*` organizations through the admin API and
never touches other tenants. `analytics_bench.py` uses a separate database (`modelmesh_bench`),
migrates it, seeds it, and drops it with `--drop`. Raw results go to `benchmarks/results/`
(git-ignored). The runs quoted below are `20261222T061927.json` and
`analytics-20261222T061844.json`.

## Gateway results

Client latency is wall-clock time per request as the benchmark client saw it. "Server" figures
are the gateway's own `latency_ms` and `gateway_overhead_ms`, read back from the analytics API
for the same time window. They are stored as integer milliseconds and cover routing, limits,
budget, cache and the provider call, but **not** HTTP parsing, authentication middleware or the
request-log write.

### Overhead (mock/echo: no provider latency, non-streaming, not cacheable)

| Concurrency | Requests | Throughput | Client p50 | p95 | p99 | max | Server overhead p50 / p95 |
|---|---|---|---|---|---|---|---|
| 1 | 400 | 88 req/s | 10.0 ms | 15.1 ms | 37.7 ms | 42.5 ms | 1 / 2 ms |
| 16 | 2,000 | 122 req/s | 117 ms | 220 ms | 324 ms | 374 ms | 19 / 38 ms |
| 64 | 2,000 | 109 req/s | 404 ms | 1,347 ms | 2,183 ms | 3,291 ms | 53 / 329 ms |

All 4,400 requests returned 200.

**Reading it.** One process tops out at about 110–120 requests/s on this machine. Beyond that,
extra concurrency only adds queueing: at 16 clients the server-side overhead is 19 ms but the
client waits 117 ms, so most of the time is spent waiting for the event loop and for one of the
10 database connections, not inside gateway logic. Capacity therefore scales by adding API
processes or replicas (the API is stateless), not by raising concurrency per process.

### Slow provider (mock/slow: 300 ms first byte, then 10 ms per token), 64 clients

| Requests | Throughput | Client p50 | p95 | p99 | Server overhead p50 / p95 |
|---|---|---|---|---|---|
| 640 | 96 req/s | 615 ms | 1,012 ms | 1,296 ms | 39 / 296 ms |

With requests spending most of their time waiting on the provider, one process keeps 64
requests in flight. The gateway's share is still dominated by queueing at this load.

### Streaming time to first token (mock/slow streamed), 32 clients

| Requests | TTFT p50 | TTFT p95 | Full stream p50 | Full stream p95 |
|---|---|---|---|---|
| 320 | 317 ms | 444 ms | 530 ms | 756 ms |

The mock provider sends its first token after 300 ms, so the gateway adds about 17 ms to the
median first token at this concurrency.

### Exact cache (temperature 0, repeated prompt), 16 clients

| | Requests | Throughput | p50 | p95 |
|---|---|---|---|---|
| Exact cache hits | 500 | 142 req/s | 98 ms | 200 ms |
| Uncached (same model, sampled) | 500 | 104 req/s | 142 ms | 266 ms |

Against a mock provider that answers instantly, a hit saves the provider call and the usage
write, not model latency. With a real provider, a hit saves the provider's whole response
time; that saving is not measured here because it depends on the provider.

### Rate limit accuracy

An organization limited to **100 requests/minute** received a burst of 300 requests from 20
parallel clients: **exactly 100 were admitted and 200 were rejected with 429.**

### Concurrency limit

An organization limited to **5 concurrent requests** received 40 slow requests from 20 parallel
clients: **10 admitted, 30 rejected with 429, and the peak number of admitted requests in
flight at once was 5** (never above the limit).

## Analytics query results

Two organizations with 500,000 request rows each (1,000,000 total) spread over 90 days with a
3 % error rate; 166,578 rows of one organization fall into the 30-day window queried. Each query
was run 5 times; the median and maximum are shown.

| Query (one organization, 30 days) | Median | Max |
|---|---|---|
| Overview (totals, success, latency, tokens, spend, cache rate) | 244 ms | 319 ms |
| Usage by day | 198 ms | 320 ms |
| Usage by model | 99 ms | 168 ms |
| Usage by day, one project | 191 ms | 277 ms |
| Latency percentiles by model | 132 ms | 419 ms |
| Provider availability (Redis-backed stats) | 1.3 ms | 1.6 ms |
| Request log, first page | 2.2 ms | 2.6 ms |
| Request log, next page (cursor) | 2.1 ms | 2.3 ms |

At this size Postgres chooses a parallel sequential scan for the 30-day aggregates (one third
of one organization's rows match), taking about 75 ms for the count alone. With 20,000 rows it
used the `ix_requests_org_created` index. The request log stays at about 2 ms because it reads
one page through the index with a keyset cursor.

**Limit.** Dashboard aggregates read raw request rows. At a few hundred thousand requests per
organization per month they stay under a second. Much larger tenants need daily rollup tables
(see [ROADMAP.md](ROADMAP.md)).

## Experiments that informed defaults

### Background request-log writes (`REQUEST_LOG_BACKGROUND`)

The request-log write (request row, attempts, usage, reservation settlement) takes about 11 ms of
a warm ~19 ms request (traced in Jaeger). Writing it after the response is sent was tried as an
opt-in mode. Two rounds each, all else equal:

| | Off (default) | On |
|---|---|---|
| c=1 p50 | 12.6 / 10.3 ms | 7.2 / 8.3 ms |
| c=16 throughput | 117 / 112 req/s | 103 / 98 req/s |
| c=64 p99 | 2.2–2.6 s | 2.2–2.6 s |

It lowers single-client latency but reduces throughput under load (background writes compete
with new requests for the event loop and the pool), and a crash between response and commit
loses that request's row. **It stays off by default.**

### Pool size

At 64 clients with `DATABASE_POOL_SIZE=40`, p99 fell to 1.67 s (max 2.3 s) from 2.2–2.6 s
(max 3.3–4.0 s) with the default of 10. The default stays at 10 because several API and worker
processes share one Postgres; size the pool per deployment.

### Trace export

With OTLP export to Jaeger on: c=1 p50 11.0 ms against 10.5 ms with it off; c=16 throughput
about 97 against 112 req/s. Sampling (`OTEL_TRACES_SAMPLER_ARG`) is the lever for busy
deployments.

## Profile (py-spy, c=16, mock/echo)

Of the API process's CPU samples, the largest single parts were:

- SQLAlchemy ORM flush and commit for the request log: about 18 %.
- Redis client round trips: about 15 % (around 8 round trips per request: auth cache, rate
  limits, concurrency slot, budget reserve and settle, circuit and stats).
- FastAPI and Starlette routing and dependency resolution: about 4 %.
- Threadpool hand-off for synchronous dependencies: about 2 % (removed by making those
  dependencies `async`).

Two changes followed: synchronous dependencies became `async`, and the request log uses bulk
ORM inserts. **Neither produced a measurable throughput change** in repeated runs; they are kept
because they remove work, not because of a number.

## Not measured

- Multiple API processes or replicas, and any horizontal scaling figure.
- Real providers (latency, error rates, cost).
- Semantic cache lookups under load (the local embedding model takes tens of ms of CPU per
  request; not benchmarked).
- Provider failure recovery time end to end (circuit-breaker behaviour is covered by tests,
  not timed here).
- Any machine other than the one above.
