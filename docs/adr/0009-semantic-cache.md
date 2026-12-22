# ADR-0009: Semantic cache with pgvector, local embeddings and final-turn matching

**Status:** Accepted (2026-12-22)

## Context
Semantic caching saves cost, but it can return wrong answers if the match is too loose,
especially in multi-turn conversations or when the system prompt or parameters differ. The default
setup must work without paid keys.

## Decision
- **Embeddings:** `EmbeddingProvider` abstraction. The default is fastembed with
  `BAAI/bge-small-en-v1.5` (384-d, ONNX, CPU), run in a worker thread. OpenAI and Gemini embedding
  providers can be added behind the same interface (planned, not implemented).
- **Storage:** `semantic_cache_entries` in Postgres with pgvector and an HNSW cosine index,
  filtered by `(organization_id, namespace, context_hash)`.
- **Matching rule:** the system prompt, all earlier turns and the generation parameters must match
  *exactly* (`context_hash`). Only the final user message is compared by similarity, with a
  default threshold of 0.95 that each project can change.
- **Disabled automatically** for high temperature, `json_schema` output, images or a
  non-user final turn, and `exact_output_required`. (Tools are not part of the v1 API.)
- **Safety net:** a hit is only served if the model that produced it is still a routing
  candidate for the request (access policy, capabilities and constraints all re-checked).

## Consequences
- **+** Tenant isolation at the query level.
- **+** Survives a Redis restart that keeps its data. If Redis loses its data, the cache
  generations restart at 0 and rows written under a higher generation become unreachable until
  they expire: answers are lost, never served stale.
- **+** Approximation stays limited to the final question.
- **−** Lower hit rate than whole-conversation embedding. This is intentional.
- **−** pgvector lookups add DB load on semantic-enabled requests. Hit rates and lookup latency
  on realistic traffic will be measured in Phase 9.
- **−** The embedding model moves little for changed numbers or entities (measured on a small
  probe, LLD §8.6), so the threshold must stay high; 0.95 is the default.
- **−** The fastembed model adds about 130 MB to the image or first-run download.

## Alternatives
- Redis vector search: fast, but ephemeral and with a weaker multi-filter story.
- A dedicated vector DB: unjustified at this scale.
