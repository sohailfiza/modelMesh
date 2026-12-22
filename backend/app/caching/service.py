"""Response cache: plan -> exact lookup -> semantic lookup -> store (LLD §8, ADR-0009).

Rules that keep a hit safe to return:

- The namespace binds an entry to tenant, project, requested model, routing policy version and
  the org/project cache generations, so a policy change or a purge makes older entries
  unreachable.
- A hit is returned only if the model that produced it is still one of the routing decision's
  candidates. Candidates already passed access policy, capability, context-window and
  cost/latency checks, so a cached answer never comes from a model the request could not use.
- Semantic matching compares only the final user message; everything else (system prompt,
  earlier turns, every generation parameter) must match exactly through ``context_hash``.
- When Redis or the embedder is unavailable the request is served uncached ("bypass"); the
  cache never fails a request.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

from app.caching.embeddings import EmbeddingProvider
from app.caching.keys import context_hash, exact_key, final_user_text, namespace
from app.caching.policy import CacheConfigStore, CachePlan, plan_for
from app.caching.store import CachedResponse, ExactCache, SemanticCache
from app.catalog.snapshot import ModelEntry
from app.gateway.schemas import GatewayChatRequest
from app.observability.logging import get_logger
from app.observability.metrics import CACHE_REQUESTS, CACHE_SIMILARITY, DEPENDENCY_ERRORS
from app.routing.types import RoutingDecision
from app.tenants.principals import ApiKeyPrincipal

log = get_logger("modelmesh.cache")

CacheResult = Literal["miss", "exact", "semantic", "bypass"]
CACHEABLE_FINISH = frozenset({"stop", "length"})


def model_allows_cache(model: ModelEntry) -> bool:
    return model.metadata.get("cache_enabled", True) is not False


@dataclass(slots=True)
class CacheLookup:
    plan: CachePlan
    result: CacheResult | None = None  # None: caching does not apply to this request
    hit: CachedResponse | None = None
    similarity: float | None = None
    ns: bytes | None = None
    key: bytes | None = None
    context: bytes | None = None
    embedding: list[float] | None = None
    embedding_model: str | None = None


class ResponseCache:
    def __init__(
        self,
        *,
        configs: CacheConfigStore,
        exact: ExactCache,
        semantic: SemanticCache,
        embedder: EmbeddingProvider | None,
    ) -> None:
        self.configs = configs
        self.exact = exact
        self.semantic = semantic
        self.embedder = embedder

    def embedder_state(self) -> str:
        return self.embedder.state if self.embedder is not None else "disabled"

    async def lookup(
        self,
        body: GatewayChatRequest,
        principal: ApiKeyPrincipal,
        decision: RoutingDecision,
        *,
        prompt_version_id: uuid.UUID | None = None,
    ) -> CacheLookup:
        allowed = {c.model.id for c in decision.candidates if model_allows_cache(c.model)}
        cfg = await self.configs.get(principal.organization_id, principal.project_id)
        plan = plan_for(body, cfg, model_cache_enabled=bool(allowed))
        out = CacheLookup(plan=plan)
        if not plan.enabled:
            return out

        try:
            generations = await self.exact.generations(
                principal.organization_id, principal.project_id
            )
        except Exception as exc:
            self._dependency_error("redis", "cache_generations", exc)
            out.result = "bypass"
            CACHE_REQUESTS.labels(layer="all", result="bypass").inc()
            return out

        out.ns = namespace(
            organization_id=principal.organization_id,
            project_id=principal.project_id,
            requested_model=body.model_name,
            policy_id=decision.policy.id,
            policy_version=decision.policy.version,
            strategy=decision.strategy,
            prompt_version_id=prompt_version_id,
            generations=generations,
        )
        consulted = False

        if plan.exact:
            out.key = exact_key(body)
            try:
                hit = await self.exact.get(out.ns, out.key)
                consulted = True
            except Exception as exc:
                self._dependency_error("redis", "cache_get", exc)
                hit = None
            if hit is not None and hit.model_id in allowed:
                out.result, out.hit, out.similarity = "exact", hit, 1.0
                CACHE_REQUESTS.labels(layer="exact", result="hit").inc()
                return out
            if consulted:
                CACHE_REQUESTS.labels(layer="exact", result="miss").inc()

        if plan.semantic:
            semantic_ok = await self._semantic_lookup(body, principal, plan, out, allowed)
            consulted = consulted or semantic_ok
            if out.hit is not None:
                return out

        out.result = "miss" if consulted else "bypass"
        if not consulted:
            CACHE_REQUESTS.labels(layer="all", result="bypass").inc()
        return out

    async def _semantic_lookup(
        self,
        body: GatewayChatRequest,
        principal: ApiKeyPrincipal,
        plan: CachePlan,
        out: CacheLookup,
        allowed: set[uuid.UUID],
    ) -> bool:
        """Returns whether the semantic layer was actually consulted."""
        embedder = self.embedder
        text = final_user_text(body)
        if embedder is None or embedder.state != "ready" or text is None or out.ns is None:
            CACHE_REQUESTS.labels(layer="semantic", result="unavailable").inc()
            return False
        try:
            out.embedding = (await embedder.embed([text]))[0]
        except Exception as exc:
            self._dependency_error("embedder", "embed", exc)
            CACHE_REQUESTS.labels(layer="semantic", result="unavailable").inc()
            return False
        out.embedding_model = embedder.model_id
        out.context = context_hash(body)
        try:
            found = await self.semantic.lookup(
                organization_id=principal.organization_id,
                ns=out.ns,
                context=out.context,
                embedding=out.embedding,
                embedding_model=embedder.model_id,
                threshold=plan.threshold,
            )
        except Exception as exc:
            self._dependency_error("postgres", "cache_semantic_lookup", exc)
            CACHE_REQUESTS.labels(layer="semantic", result="unavailable").inc()
            return False
        if found is not None and found[0].model_id in allowed:
            out.result, out.hit, out.similarity = "semantic", found[0], found[1]
            CACHE_REQUESTS.labels(layer="semantic", result="hit").inc()
            CACHE_SIMILARITY.observe(found[1])
        else:
            CACHE_REQUESTS.labels(layer="semantic", result="miss").inc()
        return True

    async def store(
        self,
        lookup: CacheLookup,
        *,
        principal: ApiKeyPrincipal,
        requested_model: str,
        model: ModelEntry,
        value: CachedResponse,
    ) -> None:
        """Best effort: a failure to store is logged and counted, never raised."""
        if lookup.result != "miss" or lookup.ns is None:
            return
        if value.finish_reason not in CACHEABLE_FINISH or not model_allows_cache(model):
            return
        if not value.content:
            return
        plan = lookup.plan
        if plan.exact and lookup.key is not None:
            try:
                await self.exact.put(lookup.ns, lookup.key, value, plan.ttl_s)
            except Exception as exc:
                self._dependency_error("redis", "cache_put", exc)
        if (
            plan.semantic
            and lookup.embedding is not None
            and lookup.context is not None
            and lookup.embedding_model is not None
        ):
            try:
                await self.semantic.store(
                    organization_id=principal.organization_id,
                    project_id=principal.project_id,
                    ns=lookup.ns,
                    context=lookup.context,
                    embedding=lookup.embedding,
                    embedding_model=lookup.embedding_model,
                    requested_model=requested_model,
                    value=value,
                    ttl_s=plan.ttl_s,
                )
            except Exception as exc:
                self._dependency_error("postgres", "cache_semantic_store", exc)

    async def purge(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
        model_id: uuid.UUID | None = None,
    ) -> int:
        """Invalidate entries. Org and project purges bump the exact-cache generation (O(1));
        a model purge cannot target exact entries by model, so it bumps the org generation too.
        Semantic rows are deleted. Returns the number of semantic rows removed."""
        if project_id is not None and model_id is None:
            await self.exact.bump("p", project_id)
        else:
            await self.exact.bump("o", organization_id)
        return await self.semantic.purge(organization_id, project_id=project_id, model_id=model_id)

    def invalidate(self) -> None:
        self.configs.invalidate()

    @staticmethod
    def _dependency_error(dependency: str, operation: str, exc: Exception) -> None:
        DEPENDENCY_ERRORS.labels(dependency, operation).inc()
        log.warning(
            "cache_dependency_error",
            dependency=dependency,
            operation=operation,
            error=type(exc).__name__,
        )
