"""Loads ``limit_policies`` for a tenant with a short in-process TTL cache."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.models import LimitPolicy
from app.rate_limiting.limiter import ScopeLimits, scope_key


@dataclass(frozen=True, slots=True)
class LimitValues:
    rpm: int | None = None
    tpm: int | None = None
    max_concurrent: int | None = None
    daily_tokens: int | None = None
    monthly_tokens: int | None = None

    @classmethod
    def from_row(cls, row: LimitPolicy) -> LimitValues:
        return cls(row.rpm, row.tpm, row.max_concurrent, row.daily_tokens, row.monthly_tokens)


@dataclass(frozen=True, slots=True)
class TenantLimits:
    global_: LimitValues | None = None
    organization: LimitValues | None = None
    end_user_default: LimitValues | None = None
    projects: dict[uuid.UUID, LimitValues] = field(default_factory=dict)
    api_keys: dict[uuid.UUID, LimitValues] = field(default_factory=dict)

    def scopes_for(
        self,
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        api_key_id: uuid.UUID | None,
        end_user: str | None,
    ) -> list[ScopeLimits]:
        out: list[ScopeLimits] = []

        def add(scope_type: str, key: str, v: LimitValues | None) -> None:
            if v is not None:
                out.append(
                    ScopeLimits(
                        scope_type,
                        key,
                        v.rpm,
                        v.tpm,
                        v.max_concurrent,
                        v.daily_tokens,
                        v.monthly_tokens,
                    )
                )

        add("global", scope_key("global", None), self.global_)
        add("organization", scope_key("organization", organization_id), self.organization)
        add("project", scope_key("project", project_id), self.projects.get(project_id))
        if api_key_id is not None:
            add("api_key", scope_key("api_key", api_key_id), self.api_keys.get(api_key_id))
        if end_user:
            add(
                "end_user",
                scope_key("end_user", None, org=organization_id, end_user=end_user),
                self.end_user_default,
            )
        return out


async def load_tenant_limits(session: AsyncSession, org_id: uuid.UUID) -> TenantLimits:
    rows = (
        await session.scalars(
            select(LimitPolicy).where(
                or_(LimitPolicy.organization_id == org_id, LimitPolicy.scope_type == "global")
            )
        )
    ).all()
    global_ = organization = end_user = None
    projects: dict[uuid.UUID, LimitValues] = {}
    keys: dict[uuid.UUID, LimitValues] = {}
    for row in rows:
        values = LimitValues.from_row(row)
        if row.scope_type == "global":
            global_ = values
        elif row.scope_type == "organization":
            organization = values
        elif row.scope_type == "end_user":
            end_user = values
        elif row.scope_type == "project" and row.scope_id is not None:
            projects[row.scope_id] = values
        elif row.scope_type == "api_key" and row.scope_id is not None:
            keys[row.scope_id] = values
    return TenantLimits(global_, organization, end_user, projects, keys)


class LimitStore:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], ttl_s: float) -> None:
        self._sessionmaker = sessionmaker
        self._ttl = ttl_s
        self._cache: dict[uuid.UUID, tuple[float, TenantLimits]] = {}

    async def get(self, org_id: uuid.UUID) -> TenantLimits:
        hit = self._cache.get(org_id)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
        async with self._sessionmaker() as session:
            limits = await load_tenant_limits(session, org_id)
        self._cache[org_id] = (time.monotonic() + self._ttl, limits)
        return limits

    def invalidate(self, org_id: uuid.UUID | None = None) -> None:
        """``None`` clears everything (used when global limits change)."""
        if org_id is None:
            self._cache.clear()
        else:
            self._cache.pop(org_id, None)
