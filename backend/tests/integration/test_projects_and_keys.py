import uuid
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utcnow
from app.database.models import ApiKey
from tests.conftest import Tenant, create_api_key, create_tenant, signup_and_login


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def add_member(client: httpx.AsyncClient, tenant: Tenant, email: str, role: str) -> None:
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/members",
        json={"email": email, "role": role},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 201


async def test_project_crud_and_pagination(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    base = f"/admin/v1/orgs/{tenant.org_id}/projects"
    h = tenant.owner.headers
    for i in range(4):
        assert (await client.post(base, json={"name": f"P {i}"}, headers=h)).status_code == 201

    page1 = (await client.get(f"{base}?limit=3", headers=h)).json()
    assert len(page1["data"]) == 3
    page2 = (await client.get(f"{base}?limit=3&cursor={page1['next_cursor']}", headers=h)).json()
    assert len(page2["data"]) == 2
    assert page2["next_cursor"] is None
    names = [p["name"] for p in page1["data"] + page2["data"]]
    assert names == ["P 3", "P 2", "P 1", "P 0", "acme app"]

    pid = page1["data"][0]["id"]
    patched = await client.patch(f"{base}/{pid}", json={"name": "Renamed"}, headers=h)
    assert patched.json()["name"] == "Renamed"
    archived = await client.post(f"{base}/{pid}/archive", headers=h)
    assert archived.json()["archived_at"] is not None
    listed = (await client.get(base, headers=h)).json()["data"]
    assert pid not in [p["id"] for p in listed]
    with_archived = (await client.get(f"{base}?include_archived=true", headers=h)).json()["data"]
    assert pid in [p["id"] for p in with_archived]


async def test_developer_cannot_create_project(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    dev = await signup_and_login(app, client, "dev@example.com")
    await add_member(client, tenant, dev.email, "developer")
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/projects", json={"name": "x"}, headers=dev.headers
    )
    assert resp.status_code == 403


async def test_api_key_shown_once_and_hashed_at_rest(
    app: FastAPI, client: httpx.AsyncClient, session: AsyncSession
) -> None:
    tenant = await create_tenant(app, client, "acme")
    created = await create_api_key(client, tenant)
    plaintext = created["key"]
    assert plaintext.startswith(f"mm_live_{created['prefix']}_")
    assert created["scopes"] == ["chat", "models:read", "usage:read"]

    listed = await client.get(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/api-keys",
        headers=tenant.owner.headers,
    )
    assert plaintext not in listed.text
    assert "key" not in listed.json()["data"][0]

    row = await session.scalar(select(ApiKey))
    assert row is not None
    assert plaintext.encode() not in row.key_hash
    assert len(row.key_hash) == 32


async def test_api_key_authenticates_gateway_requests(
    app: FastAPI, client: httpx.AsyncClient, session: AsyncSession
) -> None:
    tenant = await create_tenant(app, client, "acme")
    created = await create_api_key(client, tenant)
    for _ in range(2):  # second call is served from the Redis auth cache
        resp = await client.get("/__test/whoami", headers=bearer(created["key"]))
        assert resp.status_code == 200
        assert resp.json()["organization_id"] == tenant.org_id
        assert resp.json()["project_id"] == tenant.project_id
    row = await session.scalar(select(ApiKey))
    assert row is not None
    assert row.last_used_at is not None


@pytest.mark.parametrize(
    "header",
    [
        {},
        {"Authorization": "Bearer nope"},
        {"Authorization": "Bearer mm_live_ABCDEFGH_" + "a" * 43},
    ],
)
async def test_invalid_api_keys_rejected(client: httpx.AsyncClient, header: dict[str, str]) -> None:
    resp = await client.get("/__test/whoami", headers=header)
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"


async def test_right_prefix_wrong_secret_rejected(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    created = await create_api_key(client, tenant)
    forged = f"mm_live_{created['prefix']}_" + "Z" * 43
    assert (await client.get("/__test/whoami", headers=bearer(forged))).status_code == 401


async def test_revocation_is_immediate_despite_cache(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant = await create_tenant(app, client, "acme")
    created = await create_api_key(client, tenant)
    assert (await client.get("/__test/whoami", headers=bearer(created["key"]))).status_code == 200
    revoke = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/api-keys/{created['id']}/revoke",
        headers=tenant.owner.headers,
    )
    assert revoke.json()["revoked_at"] is not None
    resp = await client.get("/__test/whoami", headers=bearer(created["key"]))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "api_key_revoked"


async def test_expired_key_rejected(
    app: FastAPI, client: httpx.AsyncClient, session: AsyncSession
) -> None:
    tenant = await create_tenant(app, client, "acme")
    created = await create_api_key(client, tenant)
    await session.execute(update(ApiKey).values(expires_at=utcnow() - timedelta(seconds=1)))
    await session.commit()
    resp = await client.get("/__test/whoami", headers=bearer(created["key"]))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "api_key_expired"


async def test_expires_at_must_be_future(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/api-keys",
        json={"name": "k", "expires_at": (utcnow() - timedelta(days=1)).isoformat()},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 400


async def test_archived_project_keys_stop_working(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    created = await create_api_key(client, tenant)
    await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/archive",
        headers=tenant.owner.headers,
    )
    # Not yet cached, so the DB check applies immediately.
    resp = await client.get("/__test/whoami", headers=bearer(created["key"]))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "project_inactive"
    new_key = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/api-keys",
        json={"name": "k"},
        headers=tenant.owner.headers,
    )
    assert new_key.status_code == 400


async def test_scopes_are_enforced(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    plain = await create_api_key(client, tenant)
    debug = await create_api_key(client, tenant, scopes=["chat", "debug"])
    denied = await client.get("/__test/needs-debug", headers=bearer(plain["key"]))
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "scope_missing"
    assert (
        await client.get("/__test/needs-debug", headers=bearer(debug["key"]))
    ).status_code == 200


async def test_unknown_scope_rejected(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/api-keys",
        json={"name": "k", "scopes": ["admin:everything"]},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 422


async def test_viewer_cannot_manage_keys(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    viewer = await signup_and_login(app, client, "viewer@example.com")
    await add_member(client, tenant, viewer.email, "viewer")
    base = f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/api-keys"
    assert (await client.get(base, headers=viewer.headers)).status_code == 403
    assert (await client.post(base, json={"name": "k"}, headers=viewer.headers)).status_code == 403


async def test_revoke_unknown_key(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/api-keys/{uuid.uuid4()}/revoke",
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 404
