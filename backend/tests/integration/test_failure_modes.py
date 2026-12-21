"""Behavior when Redis is unavailable (HLD §6.2): auth paths fail open to Postgres."""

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
