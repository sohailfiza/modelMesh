"""Async engine and session factory.

Transaction boundaries are explicit: services call ``session.commit()`` at the end of a use case.
The request-scoped session is closed (and any uncommitted work rolled back) by the dependency.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.settings import Settings
from app.database import tenant_scope
from app.observability.tracing import instrument_engine


class Database:
    def __init__(self, settings: Settings) -> None:
        self.engine: AsyncEngine = create_async_engine(
            settings.database_url,
            pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
            pool_timeout=settings.database_pool_timeout_s,
            pool_pre_ping=True,
            echo=settings.database_echo,
            connect_args={"server_settings": {"application_name": settings.app_name}},
        )
        instrument_engine(self.engine)
        tenant_scope.configure(enabled=settings.database_tenant_rls)
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)

    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.sessionmaker() as session:
            yield session

    async def ping(self) -> None:
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def current_revision(self) -> str | None:
        async with self.engine.connect() as conn:
            result = await conn.execute(text("SELECT version_num FROM alembic_version"))
            return result.scalar_one_or_none()

    async def tenant_role_usable(self) -> bool:
        """Whether the login role can switch to the row-level-security tenant role."""
        async with self.engine.connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :role) "
                    "AND pg_has_role(current_user, :role, 'MEMBER')"
                ),
                {"role": tenant_scope.TENANT_ROLE},
            )
            return bool(result.scalar())

    async def dispose(self) -> None:
        await self.engine.dispose()
