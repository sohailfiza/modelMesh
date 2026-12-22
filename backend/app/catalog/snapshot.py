"""An immutable in-memory view of the provider/model registry and active prices.

The gateway reads the catalog on every request, so it is cached in-process and rebuilt at most
every ``catalog_cache_ttl_s`` seconds (or immediately after an admin change in this process).
Other replicas see admin changes within the TTL.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.billing.pricing import Price
from app.core.time import utcnow
from app.database.models import LLMModel, ModelPricing, Provider


@dataclass(frozen=True, slots=True)
class ModelEntry:
    id: uuid.UUID
    provider: str
    name: str
    provider_model_id: str
    capabilities: frozenset[str]
    context_window: int
    max_output_tokens: int
    default_max_output_tokens: int
    status: str
    provider_enabled: bool
    price: Price | None
    metadata: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.name}"

    @property
    def active(self) -> bool:
        return self.status == "active" and self.provider_enabled


class CatalogSnapshot:
    def __init__(self, models: Iterable[ModelEntry]) -> None:
        self.models: tuple[ModelEntry, ...] = tuple(sorted(models, key=lambda m: m.ref))
        self._by_ref = {m.ref: m for m in self.models}
        self._by_id = {m.id: m for m in self.models}
        by_name: dict[str, list[ModelEntry]] = {}
        for m in self.models:
            by_name.setdefault(m.name, []).append(m)
        self._by_name = by_name

    def get(self, ref: str) -> ModelEntry | None:
        return self._by_ref.get(ref)

    def by_id(self, model_id: uuid.UUID) -> ModelEntry | None:
        return self._by_id.get(model_id)

    def resolve(self, name: str) -> ModelEntry | None:
        """``provider/name`` exactly, or a bare name when it is unique across providers."""
        if "/" in name:
            return self._by_ref.get(name)
        matches = self._by_name.get(name, [])
        return matches[0] if len(matches) == 1 else None

    def is_ambiguous(self, name: str) -> bool:
        return "/" not in name and len(self._by_name.get(name, [])) > 1


async def load_snapshot(session: AsyncSession) -> CatalogSnapshot:
    providers = {p.id: p for p in (await session.scalars(select(Provider))).all()}
    now = utcnow()
    # The price in force now (a scheduled future price is not used before its start).
    prices = {
        p.model_id: p
        for p in (
            await session.scalars(
                select(ModelPricing).where(
                    ModelPricing.effective_from <= now,
                    or_(ModelPricing.effective_to.is_(None), ModelPricing.effective_to > now),
                )
            )
        ).all()
    }
    entries = []
    for m in (await session.scalars(select(LLMModel))).all():
        provider = providers[m.provider_id]
        pr = prices.get(m.id)
        entries.append(
            ModelEntry(
                id=m.id,
                provider=provider.slug,
                name=m.name,
                provider_model_id=m.provider_model_id,
                capabilities=frozenset(m.capabilities),
                context_window=m.context_window,
                max_output_tokens=m.max_output_tokens,
                default_max_output_tokens=m.default_max_output_tokens,
                status=m.status,
                provider_enabled=provider.enabled,
                price=Price(
                    pricing_id=pr.id,
                    version=pr.version,
                    input_per_mtok=pr.input_per_mtok,
                    output_per_mtok=pr.output_per_mtok,
                    cached_input_per_mtok=pr.cached_input_per_mtok,
                    cache_write_per_mtok=pr.cache_write_per_mtok,
                    currency=pr.currency,
                )
                if pr
                else None,
                metadata=dict(m.metadata_),
            )
        )
    return CatalogSnapshot(entries)


class CatalogCache:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], ttl_s: float) -> None:
        self._sessionmaker = sessionmaker
        self._ttl_s = ttl_s
        self._snapshot: CatalogSnapshot | None = None
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self) -> CatalogSnapshot:
        snap = self._snapshot
        if snap is not None and time.monotonic() - self._loaded_at < self._ttl_s:
            return snap
        async with self._lock:  # one reload at a time; others wait and reuse it
            if self._snapshot is not None and time.monotonic() - self._loaded_at < self._ttl_s:
                return self._snapshot
            async with self._sessionmaker() as session:
                self._snapshot = await load_snapshot(session)
            self._loaded_at = time.monotonic()
            return self._snapshot

    def invalidate(self) -> None:
        self._loaded_at = 0.0
