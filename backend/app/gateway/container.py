"""Builds the gateway object graph once per process (dependency injection by construction)."""

from __future__ import annotations

from dataclasses import dataclass

from app.budgets.manager import BudgetManager, BudgetStore
from app.caching.embeddings import build_embedder
from app.caching.policy import CacheConfig, CacheConfigStore
from app.caching.service import ResponseCache
from app.caching.store import ExactCache, SemanticCache
from app.catalog.snapshot import CatalogCache
from app.core.redis import RedisClient
from app.core.settings import Settings
from app.database.session import Database
from app.experiments.assign import ExperimentAssigner
from app.gateway.admission import AdmissionControl
from app.gateway.idempotency import IdempotencyStore
from app.gateway.payloads import PayloadPolicyStore
from app.gateway.request_log import RequestLogWriter
from app.gateway.service import ChatCompletionService
from app.prompts.resolver import PromptResolver
from app.providers.registry import ProviderRegistry
from app.rate_limiting.limiter import RateLimiter
from app.rate_limiting.policies import LimitStore
from app.reliability.breaker import BreakerConfig, CircuitBreaker
from app.reliability.executor import ReliableExecutor
from app.routing.policies import PolicyStore
from app.routing.router import Router
from app.routing.stats import ModelStatsStore


@dataclass
class Gateway:
    catalog: CatalogCache
    policies: PolicyStore
    stats: ModelStatsStore
    breaker: CircuitBreaker
    router: Router
    executor: ReliableExecutor
    chat: ChatCompletionService
    providers: ProviderRegistry
    admission: AdmissionControl
    cache: ResponseCache
    prompts: PromptResolver
    experiments: ExperimentAssigner
    payloads: PayloadPolicyStore

    def invalidate_caches(self) -> None:
        self.catalog.invalidate()
        self.policies.invalidate()
        self.stats.clear_cache()
        self.admission.invalidate()
        self.cache.invalidate()
        self.prompts.invalidate()
        self.experiments.invalidate()
        self.payloads.invalidate()


def build_gateway(
    settings: Settings, db: Database, redis: RedisClient, providers: ProviderRegistry
) -> Gateway:
    catalog = CatalogCache(db.sessionmaker, settings.catalog_cache_ttl_s)
    policies = PolicyStore(db.sessionmaker, settings.policy_cache_ttl_s)
    stats = ModelStatsStore(redis)
    breaker = CircuitBreaker(BreakerConfig.from_settings(settings), redis)
    router = Router(stats=stats, breaker=breaker, provider_configured=providers.has)
    executor = ReliableExecutor(registry=providers, breaker=breaker, stats=stats, settings=settings)
    admission = AdmissionControl(
        settings=settings,
        limiter=RateLimiter(redis, lease_s=settings.concurrency_lease_s),
        limits=LimitStore(db.sessionmaker, settings.limit_cache_ttl_s),
        budgets=BudgetManager(redis, db.sessionmaker),
        budget_store=BudgetStore(db.sessionmaker, settings.budget_cache_ttl_s),
    )
    cache = ResponseCache(
        configs=CacheConfigStore(
            db.sessionmaker, CacheConfig.from_settings(settings), settings.cache_config_ttl_s
        ),
        exact=ExactCache(redis),
        semantic=SemanticCache(db.sessionmaker),
        embedder=build_embedder(settings.embedding_provider, settings.embedding_cache_dir),
    )
    prompts = PromptResolver(db.sessionmaker, settings.prompt_cache_ttl_s)
    experiments = ExperimentAssigner(db.sessionmaker, settings.experiment_cache_ttl_s)
    payloads = PayloadPolicyStore(db.sessionmaker, settings.cache_config_ttl_s)
    chat = ChatCompletionService(
        settings=settings,
        catalog=catalog,
        policies=policies,
        router=router,
        executor=executor,
        request_log=RequestLogWriter(
            db.sessionmaker,
            background=settings.request_log_background,
            max_pending=settings.request_log_max_pending,
        ),
        idempotency=IdempotencyStore(
            redis, lock_ttl_s=settings.idempotency_lock_ttl_s, ttl_s=settings.idempotency_ttl_s
        ),
        admission=admission,
        cache=cache,
        prompts=prompts,
        experiments=experiments,
        payloads=payloads,
    )
    return Gateway(
        catalog,
        policies,
        stats,
        breaker,
        router,
        executor,
        chat,
        providers,
        admission,
        cache,
        prompts,
        experiments,
        payloads,
    )
