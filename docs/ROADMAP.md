# Roadmap

_Last updated: 2026-12-22 (end of Phase 9)._ What exists today is in
[IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md). Everything here is **not implemented**.
The order reflects value against effort for a small team, not commitments.

## Next: close the verification gaps

These are cheap and turn existing claims into checked facts.

1. **Run CI on GitHub.** The workflow exists and passes `actionlint`, but it has never run.
2. **Live provider smoke tests.** `tests/live` covers OpenAI, Anthropic and Gemini with tiny
   requests. They need keys and make small billed requests; they have never been run.
3. **Measure on server hardware** with several API replicas, to replace the single-laptop
   figures in [BENCHMARKS.md](BENCHMARKS.md).
4. **Tested backup and restore** procedure for Postgres.

## Performance

| Item | Why | Notes |
|---|---|---|
| Consolidate Redis round trips | About 8 per request and ~15 % of API CPU in the profile | One Lua script for auth-cache check, rate limits, concurrency slot and budget reservation |
| Daily rollup tables for analytics | Dashboard aggregates read raw rows: ~0.2–0.25 s at 166k rows in the window | Roll up by org, project, model and day in the worker; keep raw rows for the request log |
| Multiple API processes per container | One process topped out at ~110–120 req/s | uvicorn `--workers` or gunicorn; or more replicas |
| Request-log write batching | ~11 ms of a ~19 ms request is the log write | Batch inserts across requests with a bounded queue; the simple background mode did not help (see benchmarks) |

## Gateway features

| Item | Notes |
|---|---|
| Tool and function calling | Pass through tool definitions and tool calls in the canonical schema; never execute tools server-side |
| `POST /v1/embeddings` | Same routing, limits and accounting as chat |
| More providers | Groq, Mistral, Cohere, Together; an OpenAI-compatible adapter for Ollama and vLLM, **with SSRF checks** on tenant-supplied base URLs |
| Provider embeddings for the semantic cache | OpenAI and Gemini embedding adapters behind the existing interface |
| BYOK | Tenant-supplied provider keys, encrypted with a KMS-managed key |
| Quality-aware routing | Evaluation scores now exist; routing on them needs freshness rules and per-task scoping so stale or unrelated scores never drive traffic |

## Platform

| Item | Notes |
|---|---|
| Budget notifications | Threshold crossings are recorded and exported as metrics; add email and webhook delivery |
| Dead-letter buffer for request-log writes | Today a failed write is counted and the row is lost; buffer in Redis and replay from the worker |
| Organization settings in the dashboard | Cache policy, payload logging and retention are API-only |
| Model creation and price recalculation in the dashboard | API-only today |
| SSO and MFA for the dashboard | OIDC first |
| Grafana dashboards | Ship JSON dashboards for the documented PromQL queries |
| Kubernetes manifests or Helm chart | After a real deployment has been done once |

## Evaluation and experiments

| Item | Notes |
|---|---|
| Sequential testing for experiments | Today interim results are flagged and no winner is declared early |
| Routing-policy variants as a first-class field | Currently a variant names a policy alias as its model |
| Human review queue | Spot-check LLM-judge scores against human labels to measure judge agreement |

## Explicitly not planned

- Microservices: the modular monolith is sufficient at the measured scale
  ([ADR-0001](adr/0001-modular-monolith.md)).
- Using an LLM to make routing decisions per request ([ADR-0006](adr/0006-deterministic-routing.md)).
- Real billing or payment collection.
