"""Postgres job queue and worker against a real database."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update

from app.core.time import utcnow
from app.database.models import Job
from app.workers.queue import ClaimedJob, JobQueue
from app.workers.worker import PermanentJobError, Recurring, Worker


def make_queue(app: FastAPI, **kw: float) -> JobQueue:
    return JobQueue(app.state.db.sessionmaker, **{"base_backoff_s": 0.0, **kw})


async def enqueue(app: FastAPI, kind: str = "test.job", **kw: object) -> object:
    async with app.state.db.sessionmaker() as s:
        job_id = await JobQueue.enqueue(s, kind, {"n": 1}, **kw)  # type: ignore[arg-type]
        await s.commit()
    return job_id


async def job(app: FastAPI, job_id: object) -> Job:
    async with app.state.db.sessionmaker() as s:
        row: Job | None = await s.get(Job, job_id)
        assert row is not None
        return row


async def test_claim_succeed_and_skip_locked(app: FastAPI) -> None:
    q = make_queue(app)
    first, second = await enqueue(app), await enqueue(app)
    a, b = await asyncio.gather(q.claim("w1"), q.claim("w2"))
    assert a is not None
    assert b is not None
    assert {a.id, b.id} == {first, second}  # concurrent claims never get the same job
    assert await q.claim("w3") is None
    assert a.attempts == 1
    assert await q.succeed(a.id, "w2") is False  # not the owner
    assert await q.succeed(a.id, "w1") is True
    row = await job(app, a.id)
    assert row.status == "succeeded"
    assert row.finished_at is not None


async def test_retry_backoff_and_exhaustion(app: FastAPI) -> None:
    q = JobQueue(app.state.db.sessionmaker, base_backoff_s=60)
    job_id = await enqueue(app, max_attempts=2)
    claimed = await q.claim("w")
    assert claimed is not None
    assert await q.fail(claimed, "w", "boom") == "retry"
    row = await job(app, job_id)
    assert row.status == "retry"
    assert row.last_error == "boom"
    assert row.run_after > utcnow() + timedelta(seconds=50)  # backed off
    assert await q.claim("w") is None  # not due yet

    async with app.state.db.sessionmaker() as s:
        await s.execute(update(Job).where(Job.id == job_id).values(run_after=func.now()))
        await s.commit()
    claimed = await q.claim("w")
    assert claimed is not None
    assert claimed.attempts == 2
    assert await q.fail(claimed, "w", "boom again") == "failed"
    assert (await job(app, job_id)).status == "failed"


async def test_lease_expiry_requeues(app: FastAPI) -> None:
    q = make_queue(app, lease_s=5)
    job_id = await enqueue(app, max_attempts=2)
    assert await q.claim("crashed-worker") is not None
    async with app.state.db.sessionmaker() as s:
        await s.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(locked_until=func.now() - timedelta(seconds=1))
        )
        await s.commit()
    assert await q.requeue_expired() == 1
    row = await job(app, job_id)
    assert row.status == "retry"
    assert row.locked_by is None
    assert await q.heartbeat(row.id, "crashed-worker") is False  # the old owner lost it
    again = await q.claim("w2")
    assert again is not None
    assert again.attempts == 2
    async with app.state.db.sessionmaker() as s:
        await s.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(locked_until=func.now() - timedelta(seconds=1))
        )
        await s.commit()
    await q.requeue_expired()
    assert (await job(app, job_id)).status == "failed"  # out of attempts


async def test_dedupe_and_recurring(app: FastAPI) -> None:
    assert await enqueue(app, dedupe_key="k") is not None
    assert await enqueue(app, dedupe_key="k") is None  # one active job per key
    q = make_queue(app)
    assert await q.enqueue_recurring("tick", 3600) is True
    assert await q.enqueue_recurring("tick", 3600) is False  # already pending
    claimed = await q.claim("w")
    assert claimed is not None
    # Claim order is by priority; recurring jobs (priority 50) come before the default 100.
    assert claimed.kind == "tick"
    await q.succeed(claimed.id, "w")
    assert await q.enqueue_recurring("tick", 3600) is False  # finished within the interval
    assert await q.enqueue_recurring("tick", 0.001) is True
    async with app.state.db.sessionmaker() as s:
        cancelled = await JobQueue.cancel_by_dedupe(s, "k")
        await s.commit()
    assert cancelled == 1


async def test_worker_runs_handlers_and_classifies_errors(app: FastAPI) -> None:
    seen: list[str] = []

    async def ok(j: ClaimedJob) -> None:
        seen.append("ok")

    async def flaky(j: ClaimedJob) -> None:
        raise RuntimeError("transient")

    async def bad(j: ClaimedJob) -> None:
        raise PermanentJobError("bad payload")

    w = Worker(make_queue(app), {"ok": ok, "flaky": flaky, "bad": bad}, worker_id="w")
    ok_id, flaky_id, bad_id = (
        await enqueue(app, "ok"),
        await enqueue(app, "flaky"),
        await enqueue(app, "bad"),
    )
    unknown_id = await enqueue(app, "unknown")
    for _ in range(3):
        await w.run_once()
    assert seen == ["ok"]
    assert (await job(app, ok_id)).status == "succeeded"
    flaky_row = await job(app, flaky_id)
    assert flaky_row.status == "retry"
    assert flaky_row.last_error == "RuntimeError: transient"
    assert (await job(app, bad_id)).status == "failed"
    assert (await job(app, unknown_id)).status == "queued"  # this worker does not claim it


async def test_lost_lease_cancels_the_handler(app: FastAPI) -> None:
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def slow(j: ClaimedJob) -> None:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    q = make_queue(app, lease_s=0.3)
    w = Worker(q, {"slow": slow}, worker_id="w")
    job_id = await enqueue(app, "slow")
    runner = asyncio.create_task(w.run_once())
    await asyncio.wait_for(started.wait(), 5)
    async with app.state.db.sessionmaker() as s:  # another worker took the job over
        await s.execute(update(Job).where(Job.id == job_id).values(locked_by="someone-else"))
        await s.commit()
    await asyncio.wait_for(runner, 5)
    assert cancelled.is_set()
    assert (await job(app, job_id)).locked_by == "someone-else"  # not overwritten


async def test_worker_loop_housekeeping_and_shutdown(app: FastAPI) -> None:
    done = asyncio.Event()

    async def tick(j: ClaimedJob) -> None:
        done.set()

    w = Worker(
        make_queue(app),
        {"tick": tick},
        worker_id="w",
        poll_interval_s=0.05,
        recurring=[Recurring("tick", 3600)],
        housekeeping_interval_s=0.05,
    )
    stop = asyncio.Event()
    loop = asyncio.create_task(w.run(stop))
    await asyncio.wait_for(done.wait(), 5)
    stop.set()
    await asyncio.wait_for(loop, 5)
    async with app.state.db.sessionmaker() as s:
        statuses = (await s.scalars(select(Job.status).where(Job.kind == "tick"))).all()
    assert statuses == ["succeeded"]


async def test_permanent_error_on_missing_handler_payload(app: FastAPI) -> None:
    from app.evaluation.executor import EvaluationExecutor

    executor = EvaluationExecutor(app.state.db.sessionmaker, app.state.gateway.chat, None)
    with pytest.raises(PermanentJobError):
        await executor.handle(
            ClaimedJob(
                id=uuid.uuid4(),
                kind="evaluation.run",
                payload={},
                attempts=1,
                max_attempts=3,
                organization_id=None,
            )
        )
