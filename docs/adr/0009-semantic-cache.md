# ADR-0009: Semantic cache with pgvector, local embeddings and final-turn matching

**Status:** Accepted (2026-12-22)

## Context
Semantic caching saves cost, but it can return wrong answers if the match is too loose,
especially in multi-turn conversations or when the system prompt or parameters differ. The default
setup must work without paid keys.

## Decision
- **Embeddings:** `EmbeddingProvider` abstraction. The default is fastembed with
  `BAAI/bge-small-en-v1.5` (384-d, ONNX, CPU), run in a thread pool. OpenAI and Gemini embedding
  providers are pluggable.
- **Storage:** `semantic_cache_entries` in Postgres with pgvector and an HNSW cosine index,
  filtered by `(organization_id, namespace, context_hash)`.
- **Matching rule:** the system prompt, all earlier turns and the generation parameters must match
  *exactly* (`context_hash`). Only the final user message is compared by similarity, with a
  default threshold of 0.95 that each project can change.
- **Disabled automatically** for tools, high temperature, `json_schema` output, and
  `exact_output_required`.

## Consequences
- **+** Tenant isolation at the query level.
- **+** Durable across Redis restarts.
- **+** Approximation stays limited to the final question.
- **−** Lower hit rate than whole-conversation embedding. This is intentional.
- **−** pgvector lookups add DB load on cache-enabled requests. Hit rates and latency will be
  measured in Phase 9.
- **−** The fastembed model adds about 130 MB to the image or first-run download.

## Alternatives
- Redis vector search: fast, but ephemeral and with a weaker multi-filter story.
- A dedicated vector DB: unjustified at this scale.
