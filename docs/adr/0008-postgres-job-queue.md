# ADR-0008: Postgres `SKIP LOCKED` job queue for background work

**Status:** Accepted (2026-12-22)

## Context
Evaluation runs, reconciliation, reaping and retention need durable, retryable background
execution. Celery would add a broker and its own operational model. RQ, arq and Dramatiq would put
job durability in Redis, which this design treats as ephemeral.

## Decision
- Use a `jobs` table with `FOR UPDATE SKIP LOCKED` claiming, lease timeouts with heartbeats,
  exponential retry, and a `max_attempts` dead state.
- A single scheduler, elected with an advisory lock, enqueues recurring jobs.
- Workers are plain asyncio processes.

## Consequences
- **+** Jobs are transactional with the data they act on. For example, creating an eval run and
  enqueueing it happen in one transaction.
- **+** No new infrastructure.
- **−** Throughput is limited to roughly hundreds of jobs per second, which is enough for this
  workload. Evaluation fan-out happens *inside* a job with bounded concurrency, not as one job per
  case.
