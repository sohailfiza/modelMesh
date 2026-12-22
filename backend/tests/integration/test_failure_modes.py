"""Behavior when Redis or Postgres is unavailable (HLD §6.2)."""

from collections.abc import AsyncIterator

import httpx
import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI

from app.main import create_app
from tests.conftest import (
    _install_test_routes,
    create_api_key,
    create_tenant,
    login,
    make_settings,
)


@pytest.fixture
async def redis_down_client(migrated_db: str) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(make_settings(redis_url="redis://127.0.0.1:1/0", redis_socket_timeout_s=0.2))
    _install_test_routes(app)
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            yield c


async def test_login_works_without_redis(
    app: FastAPI, client: httpx.AsyncClient, redis_down_client: httpx.AsyncClient
) -> None:
    await create_tenant(app, client, "acme")  # creates owner@acme.example.com
    user = await login(redis_down_client, "owner@acme.example.com")
    me = await redis_down_client.get("/admin/v1/auth/me", headers=user.headers)
    assert me.status_code == 200


async def test_api_key_auth_falls_back_to_database(
    app: FastAPI, client: httpx.AsyncClient, redis_down_client: httpx.AsyncClient
) -> None:
    tenant = await create_tenant(app, client, "acme")
    key = await create_api_key(client, tenant)
    resp = await redis_down_client.get(
        "/__test/whoami", headers={"Authorization": f"Bearer {key['key']}"}
    )
    assert resp.status_code == 200
    assert resp.json()["project_id"] == tenant.project_id


async def test_revocation_still_applies_without_redis(
    app: FastAPI, client: httpx.AsyncClient, redis_down_client: httpx.AsyncClient
) -> None:
    tenant = await create_tenant(app, client, "acme")
    key = await create_api_key(client, tenant)
    await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/api-keys/{key['id']}/revoke",
        headers=tenant.owner.headers,
    )
    resp = await redis_down_client.get(
        "/__test/whoami", headers={"Authorization": f"Bearer {key['key']}"}
    )
    assert resp.status_code == 401


async def test_gateway_serves_requests_without_redis(
    app: FastAPI, client: httpx.AsyncClient, redis_down_client: httpx.AsyncClient
) -> None:
    from app.catalog.sync import sync_catalog

    async with app.state.db.sessionmaker() as s:
        await sync_catalog(s)
    tenant = await create_tenant(app, client, "acme")
    key = await create_api_key(client, tenant)
    resp = await redis_down_client.post(
        "/v1/chat/completions",
        json={"model": "mock/echo", "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": f"Bearer {key['key']}"},
    )
    assert resp.status_code == 200, resp.text
    # Idempotency cannot be guaranteed without Redis, so it is refused rather than ignored.
    resp = await redis_down_client.post(
        "/v1/chat/completions",
        json={"model": "mock/echo", "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": f"Bearer {key['key']}", "Idempotency-Key": "k"},
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "idempotency_unavailable")


async def test_request_deadline(app: FastAPI, client: httpx.AsyncClient) -> None:
    from app.catalog.sync import sync_catalog

    async with app.state.db.sessionmaker() as s:
        await sync_catalog(s)
    tenant = await create_tenant(app, client, "acme")
    key = await create_api_key(client, tenant)
    short = create_app(make_settings(request_deadline_s=0.15))
    async with LifespanManager(short):
        transport = httpx.ASGITransport(app=short)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            resp = await c.post(
                "/v1/chat/completions",
                json={"model": "mock/slow", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": f"Bearer {key['key']}"},
            )
    assert resp.status_code == 504
    assert resp.json()["error"]["code"] in {"deadline_exceeded", "provider_timeout"}


async def test_cache_is_bypassed_without_redis(
    app: FastAPI, client: httpx.AsyncClient, redis_down_client: httpx.AsyncClient
) -> None:
    from sqlalchemy import select

    from app.catalog.sync import sync_catalog
    from app.database.models import RequestLog

    async with app.state.db.sessionmaker() as s:
        await sync_catalog(s)
    tenant = await create_tenant(app, client, "acme")
    key = await create_api_key(client, tenant)
    resp = await redis_down_client.post(
        "/v1/chat/completions",
        json={
            "model": "mock/echo",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0,
        },
        headers={"Authorization": f"Bearer {key['key']}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["X-ModelMesh-Cache"] == "bypass"
    async with app.state.db.sessionmaker() as s:
        row = await s.scalar(select(RequestLog).where(RequestLog.organization_id == tenant.org_id))
    assert row is not None
    assert row.cache_result == "bypass"


# --- Postgres unavailable ---------------------------------------------------------------------


@pytest.fixture
async def db_down_client(migrated_db: str) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        make_settings(
            database_url="postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none",
            database_pool_timeout_s=0.5,
        )
    )
    _install_test_routes(app)
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            yield c


async def test_database_outage_is_a_structured_503(db_down_client: httpx.AsyncClient) -> None:
    # Login and an uncached API key both need Postgres.
    resp = await db_down_client.post(
        "/admin/v1/auth/login", json={"email": "a@b.example.com", "password": "x" * 12}
    )
    assert resp.status_code == 503, resp.text
    body = resp.json()["error"]
    assert (body["type"], body["code"]) == ("service_unavailable", "database_unavailable")
    assert "127.0.0.1" not in resp.text
    assert "nobody" not in resp.text
    assert resp.headers["retry-after"] == "5"

    resp = await db_down_client.post(
        "/v1/chat/completions",
        json={"model": "mock/echo", "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": "Bearer mm_live_abcdefgh_" + "x" * 43},
    )
    assert resp.status_code == 503, resp.text
    assert resp.json()["error"]["code"] == "database_unavailable"


async def test_request_log_failure_does_not_fail_the_response(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.catalog.sync import sync_catalog
    from app.observability.metrics import REQUEST_LOG_FAILURES

    async with app.state.db.sessionmaker() as s:
        await sync_catalog(s)
    tenant = await create_tenant(app, client, "acme")
    key = await create_api_key(client, tenant)
    headers = {"Authorization": f"Bearer {key['key']}"}
    body = {"model": "mock/echo", "messages": [{"role": "user", "content": "hi"}]}
    assert (
        await client.post("/v1/chat/completions", json=body, headers=headers)
    ).status_code == 200

    writer = app.state.gateway.chat._request_log
    original = writer._sessionmaker
    broken = create_async_engine(
        "postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none", pool_timeout=0.5
    )
    writer._sessionmaker = async_sessionmaker(broken)
    before = REQUEST_LOG_FAILURES._value.get()
    try:
        resp = await client.post("/v1/chat/completions", json=body, headers=headers)
    finally:
        writer._sessionmaker = original
        await broken.dispose()
    # The provider already answered (and may have billed): the client still gets the answer.
    assert resp.status_code == 200, resp.text
    assert resp.json()["choices"][0]["message"]["content"] == "Echo: hi"
    assert REQUEST_LOG_FAILURES._value.get() == before + 1


async def test_background_request_log_is_written_after_the_response(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """REQUEST_LOG_BACKGROUND (opt-in): the response does not wait for the
    write; ``drain`` (called at shutdown) lands every pending row."""
    import asyncio
    import uuid

    from app.catalog.sync import sync_catalog
    from app.database.models import RequestLog

    async with app.state.db.sessionmaker() as s:
        await sync_catalog(s)
    tenant = await create_tenant(app, client, "acme")
    key = await create_api_key(client, tenant)
    writer = app.state.gateway.chat.request_log
    gate = asyncio.Event()
    original_write = writer.write

    async def slow_write(entry):  # type: ignore[no-untyped-def]
        await gate.wait()  # hold the write until the response has been checked
        return await original_write(entry)

    writer._background, writer.write = True, slow_write
    try:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "mock/echo", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {key['key']}"},
        )
        assert resp.status_code == 200  # returned while the write is still held
        assert writer.pending == 1
        request_id = uuid.UUID(resp.json()["modelmesh"]["request_id"])
        async with app.state.db.sessionmaker() as s:
            assert await s.get(RequestLog, request_id) is None
        gate.set()
        await writer.drain()
        assert writer.pending == 0
        async with app.state.db.sessionmaker() as s:
            assert await s.get(RequestLog, request_id) is not None
    finally:
        writer._background = False
        del writer.write  # back to the class method
