# Model Routing Architecture

Status: **Implemented** (Phase 3). Quality-based routing is **planned**: it needs evaluation
scores, which arrive in Phase 6, so it is deliberately absent rather than approximated.

Routing is deterministic and explainable. No LLM takes part in a routing decision. The same
inputs give the same decision. The weighted strategy is seeded by the request id, so a decision
can be reproduced from the request log.

## 1. Pipeline

```mermaid
flowchart TD
    A[requested model] --> B{"provider/name?"}
    B -- yes --> E[explicit: that model first,<br/>fallbacks from the 'default' policy]
    B -- no --> C{alias of a routing policy?}
    C -- yes --> F[policy candidates + strategy]
    C -- no --> D{"auto?"}
    D -- yes --> G["'default' policy, else every active model, lowest_cost"]
    D -- no --> H{unique bare model name?}
    H -- yes --> E
    H -- no --> X[400 unknown_model / ambiguous]
    E & F & G --> I[hard filters, in order]
    I --> J[rank with the strategy]
    J --> K[fallback rules: enabled? same provider only? max candidates]
    K --> L[RoutingDecision + explanation]
```

Code: `app/routing/router.py` (pipeline), `strategies.py` (ranking), `policies.py` (loading and
caching), `stats.py` (rolling stats), `types.py` (value objects).

### Policy resolution

- Policy names resolve with precedence **project > organization > platform**. A project-level
  policy called `default` overrides the org-level `default`.
- `auto` uses the tenant's `default` policy. If none exists, the built-in fallback is every
  active model, ranked `lowest_cost`.
- `auto` is a reserved name and cannot be used for a policy.

### Hard filters

Each rejected candidate keeps a reason code. Codes are returned in the debug decision, stored in
`requests.routing_decision`, and counted in `mm_routing_rejections_total{reason}`.

| Order | Reason | Rule |
|---|---|---|
| 1 | `access_policy` | The org-level and project-level access policies must **both** permit the model |
| 2 | `provider_unconfigured` | No credentials for the provider in this deployment |
| 3 | `model_inactive` | Model status is not `active`, or the provider is disabled |
| 4 | `capability_missing` | The request needs capabilities the model lacks (`streaming`, `json_mode`, `json_schema`, `vision`) |
| 5 | `max_output_tokens` | `max_tokens` is larger than the model's output limit |
| 6 | `context_window` | Estimated input plus output tokens exceed the context window |
| 7 | `circuit_open` | The circuit breaker for `provider/model` is open |
| 8 | `max_cost` / `price_unknown` | The estimated maximum cost exceeds the constraint. With a cost cap set, an unpriced model is rejected because its cost cannot be checked. |
| 9 | `max_latency` | Rolling p95 exceeds the constraint. This applies only with at least 20 samples; otherwise the candidate is kept and marked `latency_unverified`. |
| – | `unknown_model` | A policy names a model that is not in the registry |
| – | `cross_provider_fallback_denied` | The access policy forbids falling back to another provider |

**An explicitly requested model is never silently replaced for client-side reasons.**

- If it is denied by access policy, the response is `403 model_not_allowed`.
- If it lacks a capability, exceeds its context window, or `max_tokens` exceeds its output
  limit, the response is a `400` that names the problem.
- Only availability problems (`circuit_open`, `provider_unconfigured`, `model_inactive`) can
  route an explicit request to a fallback. The explanation then says so.

### Constraints

- A policy's `constraints` (`max_cost_usd`, `max_latency_ms`) can be **tightened** by the client
  through `modelmesh.routing`, never loosened.
- The access policy's `max_cost_per_request_usd` caps both.
- The cost estimate is an upper bound: every input token at the uncached price, plus the full
  output allowance. Input tokens are estimated at about 4 characters per token
  (`billing/tokens.py`).

## 2. Strategies

| Strategy | Primary choice | Data | Notes |
|---|---|---|---|
| `explicit` | The requested model, then the `default` policy's candidates by priority | config | Used automatically for `provider/model` requests |
| `priority` | Highest `priority` | policy config | Ties broken by model ref |
| `capability` | Highest priority among capable models | registry | Capability matching is the filter step |
| `lowest_cost` | Lowest estimated request cost | pricing registry | Unpriced models are ranked last |
| `lowest_latency` | Lowest rolling p50 | Redis stats | Models with fewer than 5 samples are ranked after the measured ones, by priority |
| `availability` | Highest success rate over the last 5 minutes | Redis stats | Models with fewer than 5 calls count as healthy, so new models still get traffic |
| `weighted` | `sha256(request_id) mod Σweights` | policy weights | Deterministic and reproducible; weight 0 is never primary |

"Policy-based routing" in the spec is the combination of these: named routing policies, tenant
access policies and constraints, with scope precedence.

To add a strategy, subclass `RoutingStrategy` in `strategies.py` and register it in
`STRATEGIES`. Then add the name to `database/models/policies.py::STRATEGIES`; it is a CHECK
constraint, so it also needs a migration.

## 3. Rolling statistics

`ModelStatsStore` keeps two Redis structures per model:

- a list of the last 200 successful latencies
- per-minute `ok`/`err` hashes with a 15-minute TTL

Only provider-health failures count as errors (`ProviderError.trips_breaker`); client errors do
not. Reads are cached in-process for 5 s. If Redis is down, stats are reported as unknown and
the stats-based strategies fall back to priority order.

For non-streaming calls the latency recorded is the full provider call. For streams it is the
whole stream, recorded at the end. The Prometheus histogram `mm_provider_latency_seconds`
records time to first event for streams.

## 4. Explanations

Every decision has a one-line `explanation`, for example:

```
policy 'cheap' [organization] strategy lowest_cost: chose mock/echo (est_cost_usd=0.0000004, price_version=1); 3 candidate(s), 0 rejected; fallbacks: mock/lorem, mock/json
```

- It is returned in `X-ModelMesh-Route` (truncated to 256 characters) and in
  `modelmesh.route.explanation`.
- The full candidate list with scores and rejections is returned only when the key has the
  `debug` scope and the request sets `modelmesh.debug`. It is always stored in
  `requests.routing_decision`.
- `POST /admin/v1/orgs/{org_id}/routing/simulate` returns the full decision for a sample request
  without calling any provider.

## 5. Caching and consistency

The model catalog (10 s TTL) and tenant policies (5 s TTL) are cached in each process. An admin
change invalidates the cache of the process that handled it immediately. Other replicas pick up
the change within the TTL. This window is accepted: routing configuration is not a security
boundary on that timescale. API-key revocation, which is one, is handled separately (Phase 1).
