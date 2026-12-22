"""Periodic maintenance: expire abandoned budget reservations, reconcile Redis budget counters
with Postgres, and delete expired semantic cache rows.

Both jobs are idempotent and safe to run on every replica at once: expiry is an atomic Lua step
per reservation (only one replica wins it), and reconciliation writes the same Postgres-derived
value wherever it runs. Until the job queue lands (Phase 6) they run as asyncio tasks inside the
API process; ``python -m app.cli budgets-maintenance`` runs one pass on demand.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.budgets.manager import BudgetManager, BudgetSpec
from app.caching.store import SemanticCache
from app.core.time import utcnow
from app.database.models import BudgetAllocation, BudgetReservation
from app.observability.logging import get_logger
from app.observability.metrics import (
    BUDGET_RESERVATIONS_EXPIRED,
    CACHE_STORE_ROWS_EXPIRED,
    DEPENDENCY_ERRORS,
)

log = get_logger("modelmesh.budgets.maintenance")


@dataclass(slots=True)
class MaintenanceResult:
    expired: int = 0
    reconciled: int = 0
    cache_rows_expired: int = 0


async def expire_reservations(
    manager: BudgetManager, sessionmaker: async_sessionmaker[AsyncSession]
) -> int:
    expired = await manager.reap()
    if not expired:
        return 0
    async with sessionmaker() as session:
        for r in expired:
            # The request may have finished and written its row after all (slow settle).
            await session.execute(
                pg_insert(BudgetReservation)
                .values(
                    id=r.request_id,
                    organization_id=r.organization_id,
                    request_id=r.request_id,
                    budget_ids=r.budget_ids,
                    estimated_cost=r.estimated_cost,
                    actual_cost=None,
                    status="expired",
                    settled_at=utcnow(),
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
        await session.commit()
    BUDGET_RESERVATIONS_EXPIRED.inc(len(expired))
    log.warning("budget_reservations_expired", count=len(expired))
    return len(expired)


async def reconcile_budgets(
    manager: BudgetManager, sessionmaker: async_sessionmaker[AsyncSession]
) -> int:
    async with sessionmaker() as session:
        rows = (
            await session.scalars(
                select(BudgetAllocation).where(BudgetAllocation.enabled.is_(True))
            )
        ).all()
    for row in rows:
        await manager.reconcile(BudgetSpec.from_row(row))
    return len(rows)


async def run_once(
    manager: BudgetManager, sessionmaker: async_sessionmaker[AsyncSession], *, reconcile: bool
) -> MaintenanceResult:
    result = MaintenanceResult()
    result.expired = await expire_reservations(manager, sessionmaker)
    if reconcile:
        result.reconciled = await reconcile_budgets(manager, sessionmaker)
    result.cache_rows_expired = await SemanticCache(sessionmaker).delete_expired()
    CACHE_STORE_ROWS_EXPIRED.inc(result.cache_rows_expired)
    return result


class MaintenanceLoop:
    def __init__(
        self,
        manager: BudgetManager,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        reaper_interval_s: float,
        reconcile_interval_s: float,
    ) -> None:
        self._manager = manager
        self._sessionmaker = sessionmaker
        self._reaper_s = reaper_interval_s
        self._reconcile_every = max(1, round(reconcile_interval_s / reaper_interval_s))
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="budget-maintenance")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(self._reaper_s)
            tick += 1
            try:
                await run_once(
                    self._manager,
                    self._sessionmaker,
                    reconcile=tick % self._reconcile_every == 0,
                )
            except (RedisError, SQLAlchemyError, OSError) as exc:
                DEPENDENCY_ERRORS.labels(dependency="budget", operation="maintenance").inc()
                log.error("budget_maintenance_failed", error=type(exc).__name__)
