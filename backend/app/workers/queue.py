"""Postgres job queue with ``FOR UPDATE SKIP LOCKED`` claiming (ADR-0008, LLD §13).

Lifecycle: ``queued`` -> ``running`` (claimed, leased) -> ``succeeded`` | ``retry`` (backoff) |
``failed`` (out of attempts, or a permanent error) | ``cancelled``. A running job's lease is
extended by heartbeats; a lease that lapses (worker crash) is returned to ``retry`` by
``requeue_expired``. Every state change checks ``locked_by`` so a worker that lost its lease
cannot overwrite the job's new owner.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, exists, func, literal, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.database.models import Job

ACTIVE = ("queued", "retry", "running")
_ACTIVE_SQL = text("status IN ('queued', 'retry', 'running')")
MAX_ERROR_CHARS = 2000


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    id: uuid.UUID
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    organization_id: uuid.UUID | None


class JobQueue:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        lease_s: float = 60.0,
        base_backoff_s: float = 5.0,
        max_backoff_s: float = 600.0,
    ) -> None:
        self._sessionmaker = sessionmaker
        self.lease_s = lease_s
        self._base_backoff_s = base_backoff_s
        self._max_backoff_s = max_backoff_s

    # --- producers --------------------------------------------------------------------------

    @staticmethod
    async def enqueue(
        session: AsyncSession,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        organization_id: uuid.UUID | None = None,
        run_after: datetime | None = None,
        max_attempts: int = 5,
        priority: int = 100,
        dedupe_key: str | None = None,
    ) -> uuid.UUID | None:
        """Insert a job in the caller's transaction (commit it with the data it acts on).

        With ``dedupe_key``, nothing is inserted while another job with that key is queued,
        retrying or running; returns None in that case."""
        job_id = uuid7()
        stmt = (
            pg_insert(Job)
            .values(
                id=job_id,
                kind=kind,
                payload=payload or {},
                organization_id=organization_id,
                run_after=run_after if run_after is not None else func.now(),
                max_attempts=max_attempts,
                priority=priority,
                dedupe_key=dedupe_key,
            )
            .on_conflict_do_nothing(index_elements=["dedupe_key"], index_where=_ACTIVE_SQL)
            .returning(Job.id)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def enqueue_recurring(self, kind: str, interval_s: float) -> bool:
        """Enqueue ``kind`` unless one is pending or running, or one finished within
        ``interval_s``. Stateless and safe to call from every worker at once (the partial unique
        index on ``dedupe_key`` rejects duplicates)."""
        key = f"recurring:{kind}"
        recent = exists().where(
            Job.dedupe_key == key,
            or_(
                Job.status.in_(ACTIVE),
                Job.finished_at > func.now() - timedelta(seconds=interval_s),
            ),
        )
        source = select(
            literal(uuid7()), literal(kind), literal(key), literal(3), literal(50)
        ).where(~recent)
        stmt = (
            pg_insert(Job)
            .from_select(["id", "kind", "dedupe_key", "max_attempts", "priority"], source)
            .on_conflict_do_nothing(index_elements=["dedupe_key"], index_where=_ACTIVE_SQL)
            .returning(Job.id)
        )
        async with self._sessionmaker() as session:
            inserted = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        return inserted is not None

    # --- consumers --------------------------------------------------------------------------

    async def claim(self, worker_id: str, kinds: frozenset[str] | None = None) -> ClaimedJob | None:
        candidate = (
            select(Job.id)
            .where(Job.status.in_(("queued", "retry")), Job.run_after <= func.now())
            .order_by(Job.priority, Job.run_after)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if kinds is not None:
            candidate = candidate.where(Job.kind.in_(kinds))
        stmt = (
            update(Job)
            .where(Job.id == candidate.scalar_subquery())
            .values(
                status="running",
                locked_by=worker_id,
                locked_until=func.now() + timedelta(seconds=self.lease_s),
                attempts=Job.attempts + 1,
            )
            .returning(
                Job.id, Job.kind, Job.payload, Job.attempts, Job.max_attempts, Job.organization_id
            )
        )
        async with self._sessionmaker() as session:
            row = (await session.execute(stmt)).first()
            await session.commit()
        if row is None:
            return None
        return ClaimedJob(
            row.id, row.kind, row.payload, row.attempts, row.max_attempts, row.organization_id
        )

    async def heartbeat(self, job_id: uuid.UUID, worker_id: str) -> bool:
        """Extend the lease. False when this worker no longer owns the job (lease lost or the
        job was cancelled): the caller should stop working on it."""
        return await self._transition(
            job_id,
            worker_id,
            locked_until=func.now() + timedelta(seconds=self.lease_s),
        )

    async def succeed(self, job_id: uuid.UUID, worker_id: str) -> bool:
        return await self._transition(
            job_id,
            worker_id,
            status="succeeded",
            locked_by=None,
            locked_until=None,
            finished_at=func.now(),
        )

    async def fail(
        self, job: ClaimedJob, worker_id: str, error: str, *, retryable: bool = True
    ) -> str:
        """Record a failure. Returns the new status: ``retry`` (with exponential backoff) or
        ``failed`` (permanent error, or out of attempts)."""
        error = error[:MAX_ERROR_CHARS]
        if retryable and job.attempts < job.max_attempts:
            delay = min(self._max_backoff_s, self._base_backoff_s * 2 ** (job.attempts - 1))
            await self._transition(
                job.id,
                worker_id,
                status="retry",
                locked_by=None,
                locked_until=None,
                last_error=error,
                run_after=func.now() + timedelta(seconds=delay),
            )
            return "retry"
        await self._transition(
            job.id,
            worker_id,
            status="failed",
            locked_by=None,
            locked_until=None,
            last_error=error,
            finished_at=func.now(),
        )
        return "failed"

    async def _transition(self, job_id: uuid.UUID, worker_id: str, **values: Any) -> bool:
        stmt = (
            update(Job)
            .where(Job.id == job_id, Job.status == "running", Job.locked_by == worker_id)
            .values(**values)
            .returning(Job.id)
        )
        async with self._sessionmaker() as session:
            updated = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        return updated is not None

    # --- maintenance ------------------------------------------------------------------------

    async def requeue_expired(self) -> int:
        """Return jobs whose lease lapsed (crashed worker) to ``retry``, or ``failed`` when they
        have used all attempts."""
        exhausted = Job.attempts >= Job.max_attempts
        stmt = (
            update(Job)
            .where(Job.status == "running", Job.locked_until < func.now())
            .values(
                status=case((exhausted, "failed"), else_="retry"),
                finished_at=case((exhausted, func.now()), else_=None),
                locked_by=None,
                locked_until=None,
                last_error="lease expired (worker stopped or lost contact)",
            )
            .returning(Job.id)
        )
        async with self._sessionmaker() as session:
            ids = (await session.execute(stmt)).scalars().all()
            await session.commit()
        return len(ids)

    @staticmethod
    async def cancel_by_dedupe(session: AsyncSession, dedupe_key: str) -> int:
        """Cancel a queued or retrying job (in the caller's transaction). Running jobs are
        stopped cooperatively by their handler."""
        stmt = (
            update(Job)
            .where(Job.dedupe_key == dedupe_key, Job.status.in_(("queued", "retry")))
            .values(status="cancelled", finished_at=func.now())
            .returning(Job.id)
        )
        return len((await session.execute(stmt)).scalars().all())
