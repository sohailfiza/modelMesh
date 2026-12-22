"""Application factory."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import admin, gateway, ops
from app.api.errors import install_error_handlers
from app.budgets.maintenance import MaintenanceLoop
from app.core.redis import RedisClient
from app.core.settings import Settings, get_settings
from app.database.session import Database
from app.gateway.container import build_gateway
from app.observability.logging import configure_logging, get_logger
from app.observability.middleware import BodySizeLimitMiddleware, RequestContextMiddleware
from app.observability.tracing import setup_tracing
from app.providers.registry import ProviderRegistry

BACKEND_DIR = Path(__file__).resolve().parent.parent
log = get_logger("modelmesh")


def expected_migration_head() -> str | None:
    config = Config()
    config.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_output=settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        app.state.db = Database(settings)
        app.state.redis = RedisClient(settings)
        app.state.providers = ProviderRegistry.from_settings(settings)
        app.state.gateway = build_gateway(
            settings, app.state.db, app.state.redis, app.state.providers
        )
        app.state.expected_revision = expected_migration_head()
        maintenance: MaintenanceLoop | None = None
        if settings.maintenance_enabled:
            maintenance = MaintenanceLoop(
                app.state.gateway.admission.budgets,
                app.state.db.sessionmaker,
                reaper_interval_s=settings.budget_reaper_interval_s,
                reconcile_interval_s=settings.budget_reconcile_interval_s,
            )
            maintenance.start()
        embedder = app.state.gateway.cache.embedder
        warmup: asyncio.Task[None] | None = None
        if embedder is not None and settings.embedding_warmup:
            # Loads in the background; requests bypass the semantic cache until it is ready.
            warmup = asyncio.create_task(embedder.warm_up())
        log.info("startup", env=settings.env, version=settings.version)
        try:
            yield
        finally:
            if warmup is not None and not warmup.done():
                warmup.cancel()
            if maintenance is not None:
                await maintenance.stop()
            # Request-log writes scheduled after responses must land before the pool closes.
            await app.state.gateway.chat.request_log.drain()
            await app.state.providers.aclose()
            await app.state.redis.close()
            await app.state.db.dispose()
            log.info("shutdown")

    app = FastAPI(
        title="ModelMesh",
        version=settings.version,
        lifespan=lifespan,
        docs_url="/docs" if settings.env != "prod" else None,
        redoc_url=None,
    )
    # Starlette runs the last-added middleware first.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-ModelMesh-Request-ID", "X-Request-ID"],
    )
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes)
    app.add_middleware(
        RequestContextMiddleware,
        trust_proxy_headers=settings.trust_proxy_headers,
        trusted_proxy_hops=settings.trusted_proxy_hops,
    )

    install_error_handlers(app)
    app.include_router(ops.router)
    app.include_router(admin.router)
    app.include_router(gateway.router)
    setup_tracing(app, settings)
    return app
