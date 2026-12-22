"""Loads access rules and routing policies for a tenant, with a short in-process TTL cache.

Precedence for routing policy names: project > organization > platform. Access policies are
cumulative: the org-level row and the project-level row must both permit a model.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.models import AccessPolicy, RoutingPolicy
from app.routing.types import (
    AccessRules,
    AccessRuleSet,
    FallbackConfig,
    PolicyCandidate,
    ResolvedPolicy,
    RoutingConstraints,
)


def rule_set_from_row(row: AccessPolicy) -> AccessRuleSet:
    return AccessRuleSet(
        allowed_providers=frozenset(row.allowed_providers)
        if row.allowed_providers is not None
        else None,
        denied_providers=frozenset(row.denied_providers),
        allowed_models=frozenset(row.allowed_models) if row.allowed_models is not None else None,
        denied_models=frozenset(row.denied_models),
        allow_cross_provider_fallback=row.allow_cross_provider_fallback,
        max_cost_per_request_usd=row.max_cost_per_request_usd,
    )


def constraints_from_dict(data: dict[str, Any]) -> RoutingConstraints:
    cost = data.get("max_cost_usd")
    latency = data.get("max_latency_ms")
    return RoutingConstraints(
        max_cost_usd=Decimal(str(cost)) if cost is not None else None,
        max_latency_ms=int(latency) if latency is not None else None,
    )


def policy_from_row(row: RoutingPolicy) -> ResolvedPolicy:
    if row.project_id is not None:
        scope = "project"
    elif row.organization_id is not None:
        scope = "organization"
    else:
        scope = "platform"
    fb = row.fallback or {}
    return ResolvedPolicy(
        id=row.id,
        name=row.name,
        strategy=row.strategy,
        candidates=tuple(
            PolicyCandidate(
                model=c["model"],
                priority=int(c.get("priority", 0)),
                weight=int(c.get("weight", 1)),
                timeout_s=float(c["timeout_s"]) if c.get("timeout_s") else None,
            )
            for c in row.candidates
        ),
        constraints=constraints_from_dict(row.constraints or {}),
        fallback=FallbackConfig(
            enabled=bool(fb.get("enabled", True)), max_candidates=int(fb.get("max_candidates", 3))
        ),
        retry=dict(row.retry or {}),
        allow_client_override=row.allow_client_override,
        scope=scope,
        version=row.version,
    )


@dataclass(frozen=True, slots=True)
class TenantPolicies:
    access: AccessRules
    routing: dict[str, ResolvedPolicy]


async def load_tenant_policies(
    session: AsyncSession, org_id: uuid.UUID, project_id: uuid.UUID
) -> TenantPolicies:
    access_rows = (
        await session.scalars(
            select(AccessPolicy).where(
                AccessPolicy.organization_id == org_id,
                or_(AccessPolicy.project_id.is_(None), AccessPolicy.project_id == project_id),
            )
        )
    ).all()
    policy_rows = (
        await session.scalars(
            select(RoutingPolicy).where(
                RoutingPolicy.enabled.is_(True),
                or_(
                    RoutingPolicy.organization_id.is_(None),
                    (RoutingPolicy.organization_id == org_id) & RoutingPolicy.project_id.is_(None),
                    (RoutingPolicy.organization_id == org_id)
                    & (RoutingPolicy.project_id == project_id),
                ),
            )
        )
    ).all()
    rank = {"platform": 0, "organization": 1, "project": 2}
    routing: dict[str, ResolvedPolicy] = {}
    for policy in sorted((policy_from_row(r) for r in policy_rows), key=lambda p: rank[p.scope]):
        routing[policy.name] = policy  # later (more specific) scopes win
    return TenantPolicies(
        access=AccessRules(tuple(rule_set_from_row(r) for r in access_rows)), routing=routing
    )


class PolicyStore:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], ttl_s: float) -> None:
        self._sessionmaker = sessionmaker
        self._ttl_s = ttl_s
        self._cache: dict[tuple[uuid.UUID, uuid.UUID], tuple[float, TenantPolicies]] = {}

    async def get(self, org_id: uuid.UUID, project_id: uuid.UUID) -> TenantPolicies:
        key = (org_id, project_id)
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < self._ttl_s:
            return hit[1]
        async with self._sessionmaker() as session:
            policies = await load_tenant_policies(session, org_id, project_id)
        self._cache[key] = (time.monotonic(), policies)
        return policies

    def invalidate(self, org_id: uuid.UUID | None = None) -> None:
        if org_id is None:
            self._cache.clear()
            return
        for key in [k for k in self._cache if k[0] == org_id]:
            del self._cache[key]
