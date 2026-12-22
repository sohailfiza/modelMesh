"""Cache configuration and per-request eligibility (LLD §8.1).

Configuration resolves platform defaults <- organization settings <- project settings <- the
request's ``modelmesh.cache`` block (each level only overrides keys it sets). A model can opt out
with ``models.metadata.cache_enabled = false``.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.caching.keys import final_user_text
from app.core.settings import Settings
from app.database.models import Organization, Project
from app.gateway.schemas import GatewayChatRequest

CacheMode = Literal["off", "exact", "semantic"]
MAX_TTL_S = 7 * 86_400


@dataclass(frozen=True, slots=True)
class CacheConfig:
    mode: CacheMode = "exact"
    ttl_s: int = 3600
    semantic_threshold: float = 0.95
    semantic_max_temperature: float = 0.3
    exact_allow_sampling: bool = False

    @classmethod
    def from_settings(cls, s: Settings) -> CacheConfig:
        return cls(
            mode=s.cache_default_mode,
            ttl_s=s.cache_default_ttl_s,
            semantic_threshold=s.cache_semantic_threshold,
            semantic_max_temperature=s.cache_semantic_max_temperature,
        )

    def merged(self, overrides: dict[str, Any] | None) -> CacheConfig:
        if not overrides:
            return self
        known = {k: v for k, v in overrides.items() if k in _FIELDS and v is not None}
        cfg = replace(self, **known)
        return replace(
            cfg,
            ttl_s=max(1, min(int(cfg.ttl_s), MAX_TTL_S)),
            semantic_threshold=min(1.0, max(0.5, float(cfg.semantic_threshold))),
        )


_FIELDS = {
    "mode",
    "ttl_s",
    "semantic_threshold",
    "semantic_max_temperature",
    "exact_allow_sampling",
}


@dataclass(frozen=True, slots=True)
class CachePlan:
    exact: bool = False
    semantic: bool = False
    ttl_s: int = 0
    threshold: float = 1.0
    reason: str | None = None  # why caching does not apply (debugging aid)

    @property
    def enabled(self) -> bool:
        return self.exact or self.semantic


def plan_for(body: GatewayChatRequest, cfg: CacheConfig, *, model_cache_enabled: bool) -> CachePlan:
    req = body.options.cache
    if req is not None:
        cfg = cfg.merged({"mode": req.mode, "ttl_s": req.ttl_s})
    if cfg.mode == "off":
        return CachePlan(reason="mode_off")
    if not model_cache_enabled:
        return CachePlan(reason="model_opt_out")
    temperature = 1.0 if body.temperature is None else body.temperature  # provider default
    deterministic = temperature == 0 or body.seed is not None
    exact = deterministic or cfg.exact_allow_sampling
    semantic = (
        cfg.mode == "semantic"
        and temperature <= cfg.semantic_max_temperature
        and not (body.response_format is not None and body.response_format.type == "json_schema")
        and not (req is not None and req.exact_output_required)
        and final_user_text(body) is not None
    )
    if not exact and not semantic:
        return CachePlan(reason="sampling")
    return CachePlan(
        exact=exact, semantic=semantic, ttl_s=cfg.ttl_s, threshold=cfg.semantic_threshold
    )


class CacheConfigStore:
    """Organization and project ``settings.cache`` with a short TTL cache."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], defaults: CacheConfig, ttl_s: float
    ) -> None:
        self._sessionmaker = sessionmaker
        self._defaults = defaults
        self._ttl = ttl_s
        self._cache: dict[tuple[uuid.UUID, uuid.UUID], tuple[float, CacheConfig]] = {}

    async def get(self, org_id: uuid.UUID, project_id: uuid.UUID) -> CacheConfig:
        key = (org_id, project_id)
        hit = self._cache.get(key)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
        async with self._sessionmaker() as session:
            org = await session.scalar(
                select(Organization.settings).where(Organization.id == org_id)
            )
            proj = await session.scalar(select(Project.settings).where(Project.id == project_id))
        cfg = self._defaults.merged((org or {}).get("cache")).merged((proj or {}).get("cache"))
        self._cache[key] = (time.monotonic() + self._ttl, cfg)
        return cfg

    def invalidate(self) -> None:
        self._cache.clear()
