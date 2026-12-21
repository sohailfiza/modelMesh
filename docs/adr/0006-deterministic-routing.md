# ADR-0006: Deterministic, pluggable routing strategies

**Status:** Accepted (2026-12-22)

## Context
Using an LLM to pick a model per request would add latency and cost, and it is not reproducible.
Operators need to understand *why* a request went where it did.

## Decision
- Routing runs in two stages: deterministic hard filters (policy, capability, context window,
  breaker, cost and latency constraints), then a ranking strategy chosen by policy.
- Strategies implement one `rank()` protocol and register by name.
- Weighted routing is deterministic per request id.
- Every decision produces a structured explanation that is stored with the request.
- Quality-based ranking is only available when backed by stored evaluation scores, and it refuses
  to rank otherwise.

## Consequences
- **+** Reproducible, explainable, and testable as pure functions over a stats snapshot.
- **+** Routing latency is in-process, apart from cached Redis stat reads.
- **−** It cannot route on semantic request content, such as "this is a coding question". A
  classifier-based task tagger is a possible future strategy, behind the same interface.
