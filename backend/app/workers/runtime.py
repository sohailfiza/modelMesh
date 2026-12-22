"""Worker process wiring: job handlers, recurring maintenance and lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Mapping

from prometheus_client import start_http_server

from app.budgets.maintenance import expire_reservations, reconcile_budgets
from app.caching.store import SemanticCache
from app.core.redis import RedisClient
from app.core.settings import Settings
from app.database.session import Database
from app.evaluation.executor import EvaluationExecutor
from app.evaluation.runs import JOB_KIND as EVAL_JOB
from app.experiments.service import complete_expired
from app.gateway.container import Gateway, build_gateway
from app.observability.logging import get_logger
from app.observability.metrics import CACHE_STORE_ROWS_EXPIRED
from app.observability.tracing import install_tracer_provider
from app.providers.registry import ProviderRegistry
from app.retention.purge import purge
from app.workers.queue import ClaimedJob, JobQueue
from app.workers.worker import Handler, Recurring, Worker

log = get_logger("modelmesh.worker")


def build_handlers(db: Database, gateway: Gateway) -> Mapping[str, Handler]:
    executor = EvaluationExecutor(db.sessionmaker, gateway.chat, gateway.cache.embedder)
    budgets = gateway.admission.budgets

    async def reap(job: ClaimedJob) -> None:
        await expire_reservations(budgets, db.sessionmaker)

    async def reconcile(job: ClaimedJob) -> None:
        await reconcile_budgets(budgets, db.sessionmaker)

    async def purge_cache(job: ClaimedJob) -> None:
        CACHE_STORE_ROWS_EXPIRED.inc(await SemanticCache(db.sessionmaker).delete_expired())

    async def expire_experiments(job: ClaimedJob) -> None:
        async with db.sessionmaker() as session:
            completed = await complete_expired(session, gateway.chat)
        if completed:
            gateway.experiments.invalidate()
            log.info("experiments_completed_at_end", count=completed)

    async def purge_retention(job: ClaimedJob) -> None:
        await purge(db.sessionmaker)

    return {
        EVAL_JOB: executor.handle,
        "budget.reap": reap,
        "budget.reconcile": reconcile,
        "cache.purge_expired": purge_cache,
        "experiments.complete_expired": expire_experiments,
        "retention.purge": purge_retention,
    }


def recurring_jobs(settings: Settings) -> list[Recurring]:
    if not settings.worker_recurring_enabled:
        return []
    return [
        Recurring("budget.reap", settings.budget_reaper_interval_s),
        Recurring("budget.reconcile", settings.budget_reconcile_interval_s),
        Recurring("cache.purge_expired", settings.cache_purge_interval_s),
        Recurring("experiments.complete_expired", settings.experiment_expiry_interval_s),
        Recurring("retention.purge", settings.retention_purge_interval_s),
    ]


async def run_worker(settings: Settings, *, once: bool = False) -> int:
    install_tracer_provider(settings)
    db = Database(settings)
    redis = RedisClient(settings)
    providers = ProviderRegistry.from_settings(settings)
    gateway = build_gateway(settings, db, redis, providers)
    worker = Worker(
        JobQueue(db.sessionmaker, lease_s=settings.job_lease_s),
        build_handlers(db, gateway),
        concurrency=settings.worker_concurrency,
        poll_interval_s=settings.worker_poll_interval_s,
        recurring=recurring_jobs(settings),
    )
    embedder = gateway.cache.embedder
    warmup = (
        asyncio.create_task(embedder.warm_up())
        if embedder is not None and settings.embedding_warmup
        else None
    )
    try:
        if once:
            if warmup is not None:
                await warmup
            await worker.housekeeping()
            job = await worker.run_once()
            print(f"worker: {'ran ' + job.kind if job else 'no job ready'}")
            return 0
        if settings.worker_metrics_port:
            start_http_server(settings.worker_metrics_port)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)
        await worker.run(stop)
        return 0
    finally:
        if warmup is not None and not warmup.done():
            warmup.cancel()
        await providers.aclose()
        await redis.close()
        await db.dispose()
