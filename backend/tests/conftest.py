"""Shared fixtures.

Integration tests need PostgreSQL and Redis. Point them at instances with:

    TEST_DATABASE_URL=postgresql+asyncpg://modelmesh:modelmesh@localhost:5432/modelmesh_test
    TEST_REDIS_URL=redis://localhost:6380/15

(the defaults match ``docker compose up postgres redis``). The test database is dropped and
re-migrated at session start. Redis keys are namespaced with a per-run prefix and deleted after
each test; nothing else on the Redis server is touched.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from asgi_lifespan import LifespanManager
from fastapi import APIRouter, FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.deps import ApiKeyDep, OrgAccessDep, SessionDep, require_scope
from app.audit.service import SYSTEM_ACTOR
from app.catalog.sync import sync_catalog
from app.core.redis import RedisClient
from app.core.settings import Settings
from app.database.base import Base
from app.database.models import Project
from app.main import BACKEND_DIR, create_app
from app.tenants.auth_service import AuthService
from app.tenants.rbac import ApiKeyScope

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://modelmesh:modelmesh@localhost:5432/modelmesh_test"
)
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15")
PASSWORD = "correct-horse-battery-staple"
_RUN_PREFIX = f"mmtest:{uuid.uuid4().hex[:8]}:"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "/integration/" in str(item.path):
            item.add_marker(pytest.mark.integration)


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "env": "test",
        "database_url": TEST_DATABASE_URL,
        "redis_url": TEST_REDIS_URL,
        "redis_key_prefix": _RUN_PREFIX,
        "jwt_secret": "test-jwt-secret-" + "x" * 32,
        "api_key_pepper": "test-pepper-" + "y" * 32,
        "refresh_cookie_secure": False,
        "log_level": "WARNING",
        "database_pool_size": 5,
        # Tests drive budget maintenance directly; no background task racing assertions.
        "maintenance_enabled": False,
        # Lexical test embedder: deterministic, no model download. FastEmbed has its own test.
        "embedding_provider": "hash",
        # Tests read request rows right after the response; the background mode has its own test.
        "request_log_background": False,
    }
    base.update(overrides)
    return Settings(**base)


def alembic_config(url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    return cfg


async def _reset_schema(url: str) -> None:
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()


@pytest.fixture(scope="session")
def migrated_db() -> str:
    """Drop and re-migrate the test database once per session (only if integration tests run)."""
    asyncio.run(_reset_schema(TEST_DATABASE_URL))
    command.upgrade(alembic_config(TEST_DATABASE_URL), "head")
    return TEST_DATABASE_URL


@pytest.fixture(scope="session")
def settings() -> Settings:
    return make_settings()


def _install_test_routes(app: FastAPI) -> None:
    """A probe route exercising gateway API-key auth before the gateway exists (Phase 3)."""
    router = APIRouter(prefix="/__test")

    @router.get("/whoami")
    async def whoami(principal: ApiKeyDep) -> dict[str, Any]:
        return {
            "organization_id": str(principal.organization_id),
            "project_id": str(principal.project_id),
            "api_key_id": str(principal.api_key_id),
            "scopes": sorted(principal.scopes),
        }

    @router.get("/needs-debug", dependencies=[require_scope(ApiKeyScope.DEBUG)])
    async def needs_debug() -> dict[str, bool]:
        return {"ok": True}

    @router.get("/orgs/{org_id}/unfiltered-projects")
    async def unfiltered_projects(access: OrgAccessDep, session: SessionDep) -> list[str]:
        """A deliberately buggy query (no organization filter) inside an org-scoped request:
        row-level security must still limit it to the caller's organization."""
        return [str(p) for p in (await session.scalars(select(Project.id))).all()]

    app.include_router(router)


@pytest.fixture(scope="session")
async def app(migrated_db: str, settings: Settings) -> AsyncIterator[FastAPI]:
    application = create_app(settings)
    _install_test_routes(application)
    async with LifespanManager(application):
        yield application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def session(app: FastAPI) -> AsyncIterator[AsyncSession]:
    async with app.state.db.sessionmaker() as s:
        yield s


@pytest.fixture
def redis(app: FastAPI) -> RedisClient:
    client: RedisClient = app.state.redis
    return client


@pytest.fixture(autouse=True)
async def _clean_state(request: pytest.FixtureRequest) -> AsyncIterator[None]:
    yield
    if "app" not in request.fixturenames:
        return
    app: FastAPI = request.getfixturevalue("app")
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with app.state.db.engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
    redis: RedisClient = app.state.redis
    keys = [k async for k in redis.client.scan_iter(match=f"{_RUN_PREFIX}*", count=500)]
    if keys:
        await redis.client.delete(*keys)
    app.state.gateway.invalidate_caches()
    app.state.gateway.breaker.clear_local()
    app.state.gateway.admission.limiter.memory.clear()


@pytest.fixture
async def catalog(app: FastAPI) -> None:
    """Seed the default provider/model catalog (tables are truncated after every test)."""
    async with app.state.db.sessionmaker() as s:
        await sync_catalog(s)
    app.state.gateway.invalidate_caches()


# --- Domain helpers --------------------------------------------------------------------------


@dataclass
class LoggedInUser:
    id: uuid.UUID
    email: str
    headers: dict[str, str]
    refresh_cookie: str


async def create_user(
    app: FastAPI, email: str, *, platform_admin: bool = False, password: str = PASSWORD
) -> uuid.UUID:
    async with app.state.db.sessionmaker() as s:
        user = await AuthService(s, app.state.redis, app.state.settings).create_user(
            email=email,
            password=password,
            display_name=None,
            is_platform_admin=platform_admin,
            actor=SYSTEM_ACTOR,
        )
        return user.id


async def login(client: httpx.AsyncClient, email: str, password: str = PASSWORD) -> LoggedInUser:
    resp = await client.post("/admin/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    me = await client.get(
        "/admin/v1/auth/me", headers={"Authorization": f"Bearer {resp.json()['access_token']}"}
    )
    return LoggedInUser(
        id=uuid.UUID(me.json()["user"]["id"]),
        email=email,
        headers={"Authorization": f"Bearer {resp.json()['access_token']}"},
        refresh_cookie=resp.cookies["mm_refresh"],
    )


async def signup_and_login(
    app: FastAPI, client: httpx.AsyncClient, email: str, *, platform_admin: bool = False
) -> LoggedInUser:
    await create_user(app, email, platform_admin=platform_admin)
    return await login(client, email)


@dataclass
class Tenant:
    owner: LoggedInUser
    org_id: str
    project_id: str


async def create_tenant(app: FastAPI, client: httpx.AsyncClient, name: str) -> Tenant:
    owner = await signup_and_login(app, client, f"owner@{name}.example.com")
    org = await client.post("/admin/v1/orgs", json={"name": name}, headers=owner.headers)
    assert org.status_code == 201, org.text
    org_id = org.json()["id"]
    project = await client.post(
        f"/admin/v1/orgs/{org_id}/projects", json={"name": f"{name} app"}, headers=owner.headers
    )
    assert project.status_code == 201, project.text
    return Tenant(owner=owner, org_id=org_id, project_id=project.json()["id"])


async def create_api_key(client: httpx.AsyncClient, tenant: Tenant, **body: Any) -> dict[str, Any]:
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/api-keys",
        json={"name": "test key", **body},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data
