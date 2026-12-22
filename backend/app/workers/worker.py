"""Asyncio worker: claims jobs, runs their handlers with a heartbeat, schedules recurring jobs.

Run with ``python -m app.cli worker``. Any number of workers can run against the same database;
claiming uses ``SKIP LOCKED`` and recurring jobs are deduplicated in Postgres (queue.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.observability.logging import get_logger
from app.observability.metrics import JOB_DURATION, JOBS_PROCESSED
from app.observability.tracing import set_attributes, span
from app.workers.queue import ClaimedJob, JobQueue

log = get_logger("modelmesh.worker")

Handler = Callable[[ClaimedJob], Coroutine[Any, Any, None]]


class PermanentJobError(Exception):
    """Raised by a handler for failures that retrying cannot fix (bad payload, missing row)."""


@dataclass(frozen=True, slots=True)
class Recurring:
    kind: str
    interval_s: float


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


class Worker:
    def __init__(
        self,
        queue: JobQueue,
        handlers: Mapping[str, Handler],
        *,
        worker_id: str | None = None,
        concurrency: int = 2,
        poll_interval_s: float = 1.0,
        recurring: Sequence[Recurring] = (),
        housekeeping_interval_s: float = 5.0,
        shutdown_grace_s: float = 20.0,
    ) -> None:
        self.queue = queue
        self.handlers = dict(handlers)
        self.worker_id = worker_id or default_worker_id()
        self.concurrency = max(1, concurrency)
        self.poll_interval_s = poll_interval_s
        self.recurring = tuple(recurring)
        self.housekeeping_interval_s = housekeeping_interval_s
        self.shutdown_grace_s = shutdown_grace_s

    async def run_once(self) -> ClaimedJob | None:
        """Claim and run at most one job to completion (tests, CLI ``--once``)."""
        job = await self.queue.claim(self.worker_id, frozenset(self.handlers))
        if job is not None:
            await self._execute(job)
        return job

    async def housekeeping(self) -> None:
        expired = await self.queue.requeue_expired()
        if expired:
            log.warning("jobs_lease_expired", count=expired)
        for r in self.recurring:
            await self.queue.enqueue_recurring(r.kind, r.interval_s)

    async def run(self, stop: asyncio.Event) -> None:
        log.info("worker_started", worker_id=self.worker_id, kinds=sorted(self.handlers))
        running: set[asyncio.Task[None]] = set()
        next_housekeeping = 0.0
        try:
            while not stop.is_set():
                now = time.monotonic()
                if now >= next_housekeeping:
                    try:
                        await self.housekeeping()
                    except Exception as exc:  # database blip: log, keep the worker alive
                        log.error("worker_housekeeping_failed", error=type(exc).__name__)
                    next_housekeeping = now + self.housekeeping_interval_s
                claimed = False
                if len(running) < self.concurrency:
                    try:
                        job = await self.queue.claim(self.worker_id, frozenset(self.handlers))
                    except Exception as exc:
                        log.error("worker_claim_failed", error=type(exc).__name__)
                        job = None
                    if job is not None:
                        claimed = True
                        task = asyncio.create_task(self._execute(job), name=f"job-{job.id}")
                        running.add(task)
                        task.add_done_callback(running.discard)
                if not claimed:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), self.poll_interval_s)
        finally:
            if running:
                log.info("worker_draining", jobs=len(running))
                _, pending = await asyncio.wait(running, timeout=self.shutdown_grace_s)
                for task in pending:
                    task.cancel()  # its lease lapses and another worker resumes it
                await asyncio.gather(*pending, return_exceptions=True)
            log.info("worker_stopped", worker_id=self.worker_id)

    async def _execute(self, job: ClaimedJob) -> None:
        # One trace per job execution; the handler's database, Redis and provider spans nest in it.
        with span(
            "modelmesh.job",
            modelmesh__job_id=str(job.id),
            modelmesh__job_kind=job.kind,
            modelmesh__job_attempt=job.attempts,
        ) as current:
            outcome = await self._execute_job(job)
            set_attributes(current, modelmesh__job_outcome=outcome)

    async def _execute_job(self, job: ClaimedJob) -> str:
        handler = self.handlers.get(job.kind)
        started = time.monotonic()
        if handler is None:
            await self.queue.fail(
                job, self.worker_id, f"no handler for {job.kind}", retryable=False
            )
            JOBS_PROCESSED.labels(kind=job.kind, outcome="failed").inc()
            return "failed"
        log.info("job_started", job_id=str(job.id), kind=job.kind, attempt=job.attempts)
        work: asyncio.Task[None] = asyncio.create_task(handler(job), name=f"handler-{job.kind}")
        lost = asyncio.Event()
        beat = asyncio.create_task(self._heartbeat(job, work, lost))
        outcome = "succeeded"
        try:
            await work  # cancelling this coroutine (shutdown) also cancels `work`
            if not await self.queue.succeed(job.id, self.worker_id):
                outcome = "lost"
        except asyncio.CancelledError:
            if not lost.is_set():
                raise  # shutdown: leave the lease to lapse; the job is retried
            outcome = "lost"  # the heartbeat lost the lease and cancelled the handler
        except PermanentJobError as exc:
            outcome = await self.queue.fail(job, self.worker_id, str(exc), retryable=False)
        except Exception as exc:
            outcome = await self.queue.fail(job, self.worker_id, f"{type(exc).__name__}: {exc}")
            log.error(
                "job_error",
                job_id=str(job.id),
                kind=job.kind,
                error=type(exc).__name__,
                outcome=outcome,
            )
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
            JOBS_PROCESSED.labels(kind=job.kind, outcome=outcome).inc()
            JOB_DURATION.labels(kind=job.kind).observe(time.monotonic() - started)
        log.info("job_finished", job_id=str(job.id), kind=job.kind, outcome=outcome)
        return outcome

    async def _heartbeat(
        self, job: ClaimedJob, work: asyncio.Task[None], lost: asyncio.Event
    ) -> None:
        interval = max(0.05, self.queue.lease_s / 3)
        while True:
            await asyncio.sleep(interval)
            try:
                owned = await self.queue.heartbeat(job.id, self.worker_id)
            except Exception as exc:
                log.warning("job_heartbeat_failed", job_id=str(job.id), error=type(exc).__name__)
                continue
            if not owned:
                log.warning("job_lease_lost", job_id=str(job.id), kind=job.kind)
                lost.set()
                work.cancel()
                return
