"""Deterministic assignment of gateway requests to experiment variants (LLD §11).

``bucket = int(sha256(f"{experiment_id}:{unit_id}")[:8], 16) % 10000``; a variant owns a range
of buckets proportional to its weight (basis points). The same unit always lands in the same
variant for a given experiment, and buckets are independent across experiments.

Running experiments are cached per project for ``ttl_s``: starting, pausing or completing an
experiment takes effect in other processes within that time.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.database.models import Experiment, ExperimentVariant
from app.tenants.principals import ApiKeyPrincipal

BUCKETS = 10_000


def bucket_of(experiment_id: uuid.UUID, unit_id: str) -> int:
    digest = hashlib.sha256(f"{experiment_id}:{unit_id}".encode()).hexdigest()
    return int(digest[:8], 16) % BUCKETS


@dataclass(frozen=True, slots=True)
class ActiveVariant:
    id: uuid.UUID
    name: str
    ordinal: int
    weight: int
    model: str | None
    prompt_version_id: uuid.UUID | None


def pick_variant(variants: Sequence[ActiveVariant], bucket: int) -> ActiveVariant:
    """Variants are ordered by ordinal and their weights sum to BUCKETS."""
    edge = 0
    for v in variants:
        edge += v.weight
        if bucket < edge:
            return v
    return variants[-1]  # unreachable when weights sum to BUCKETS; keeps the function total


@dataclass(frozen=True, slots=True)
class ActiveExperiment:
    id: uuid.UUID
    match_model: str | None
    match_prompt: str | None
    unit: str
    starts_at: datetime | None
    ends_at: datetime | None
    variants: tuple[ActiveVariant, ...]

    def matches(self, requested_model: str, prompt_name: str | None) -> bool:
        if self.match_model is not None and self.match_model != requested_model:
            return False
        return self.match_prompt is None or self.match_prompt == prompt_name

    def in_window(self, now: datetime) -> bool:
        if self.starts_at is not None and now < self.starts_at:
            return False
        return self.ends_at is None or now < self.ends_at

    @property
    def specificity(self) -> int:
        return (self.match_model is not None) + (self.match_prompt is not None)


@dataclass(frozen=True, slots=True)
class Assignment:
    experiment_id: uuid.UUID
    variant: ActiveVariant
    unit_id: str
    bucket: int


def unit_for(
    unit: str, *, request_id: uuid.UUID, end_user: str | None, api_key_id: uuid.UUID | None
) -> str | None:
    """None means the request cannot be enrolled (no end-user id, or an internal caller without
    an API key): guessing a unit would break the per-unit consistency the experiment needs."""
    if unit == "request":
        return str(request_id)
    if unit == "end_user":
        return end_user
    return str(api_key_id) if api_key_id is not None else None


async def load_running(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> list[ActiveExperiment]:
    rows = (
        await session.scalars(
            select(Experiment)
            .where(
                Experiment.organization_id == organization_id,
                Experiment.project_id == project_id,
                Experiment.status == "running",
            )
            .order_by(Experiment.started_at, Experiment.id)
        )
    ).all()
    if not rows:
        return []
    variants = (
        await session.scalars(
            select(ExperimentVariant)
            .where(ExperimentVariant.experiment_id.in_([r.id for r in rows]))
            .order_by(ExperimentVariant.experiment_id, ExperimentVariant.ordinal)
        )
    ).all()
    by_exp: dict[uuid.UUID, list[ActiveVariant]] = {}
    for v in variants:
        by_exp.setdefault(v.experiment_id, []).append(
            ActiveVariant(v.id, v.name, v.ordinal, v.weight, v.model, v.prompt_version_id)
        )
    return [
        ActiveExperiment(
            id=r.id,
            match_model=r.match_model,
            match_prompt=r.match_prompt,
            unit=r.assignment_unit,
            starts_at=r.starts_at,
            ends_at=r.ends_at,
            variants=tuple(by_exp.get(r.id, ())),
        )
        for r in rows
    ]


class ExperimentAssigner:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], ttl_s: float) -> None:
        self._sessionmaker = sessionmaker
        self._ttl_s = ttl_s
        self._cache: dict[tuple[uuid.UUID, uuid.UUID], tuple[float, list[ActiveExperiment]]] = {}

    def invalidate(self, organization_id: uuid.UUID | None = None) -> None:
        if organization_id is None:
            self._cache.clear()
            return
        for key in [k for k in self._cache if k[0] == organization_id]:
            del self._cache[key]

    async def _running(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> list[ActiveExperiment]:
        key = (organization_id, project_id)
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < self._ttl_s:
            return hit[1]
        async with self._sessionmaker() as session:
            running = await load_running(session, organization_id, project_id)
        self._cache[key] = (time.monotonic(), running)
        return running

    async def assign(
        self,
        principal: ApiKeyPrincipal,
        *,
        requested_model: str,
        prompt_name: str | None,
        end_user: str | None,
        request_id: uuid.UUID,
    ) -> Assignment | None:
        running = await self._running(principal.organization_id, principal.project_id)
        if not running:
            return None
        now = utcnow()
        eligible = [
            e
            for e in running
            if e.variants and e.in_window(now) and e.matches(requested_model, prompt_name)
        ]
        if not eligible:
            return None
        # The most specific match wins (model + prompt over either alone); ties go to the
        # experiment started first. A request is enrolled in at most one experiment.
        exp = max(eligible, key=lambda e: e.specificity)
        unit_id = unit_for(
            exp.unit, request_id=request_id, end_user=end_user, api_key_id=principal.api_key_id
        )
        if unit_id is None:
            return None
        bucket = bucket_of(exp.id, unit_id)
        return Assignment(exp.id, pick_variant(exp.variants, bucket), unit_id, bucket)
