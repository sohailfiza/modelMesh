import httpx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import AuditLog
from tests.conftest import create_tenant, signup_and_login


async def test_creator_becomes_owner(app: FastAPI, client: httpx.AsyncClient) -> None:
    user = await signup_and_login(app, client, "a@example.com")
    resp = await client.post("/admin/v1/orgs", json={"name": "Acme Inc"}, headers=user.headers)
    assert resp.status_code == 201
    assert resp.json()["slug"] == "acme-inc"
    orgs = (await client.get("/admin/v1/orgs", headers=user.headers)).json()
    assert [(o["slug"], o["role"]) for o in orgs] == [("acme-inc", "owner")]


async def test_duplicate_slug_conflicts(app: FastAPI, client: httpx.AsyncClient) -> None:
    user = await signup_and_login(app, client, "a@example.com")
    await client.post("/admin/v1/orgs", json={"name": "Acme"}, headers=user.headers)
    resp = await client.post("/admin/v1/orgs", json={"name": "ACME"}, headers=user.headers)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "slug_taken"


async def test_invalid_slug_rejected(app: FastAPI, client: httpx.AsyncClient) -> None:
    user = await signup_and_login(app, client, "a@example.com")
    resp = await client.post(
        "/admin/v1/orgs", json={"name": "X", "slug": "Bad Slug!"}, headers=user.headers
    )
    assert resp.status_code == 422


async def test_update_requires_admin(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    viewer = await signup_and_login(app, client, "viewer@example.com")
    await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/members",
        json={"email": viewer.email, "role": "viewer"},
        headers=tenant.owner.headers,
    )
    assert (
        await client.get(f"/admin/v1/orgs/{tenant.org_id}", headers=viewer.headers)
    ).status_code == 200
    denied = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}", json={"name": "Hacked"}, headers=viewer.headers
    )
    assert denied.status_code == 403
    ok = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}", json={"name": "Acme 2"}, headers=tenant.owner.headers
    )
    assert ok.status_code == 200
    assert ok.json()["name"] == "Acme 2"


async def test_unknown_settings_rejected(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    resp = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}",
        json={"settings": {"surprise": True}},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 400


async def test_member_lifecycle(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    dev = await signup_and_login(app, client, "dev@example.com")
    base = f"/admin/v1/orgs/{tenant.org_id}/members"
    h = tenant.owner.headers

    added = await client.post(
        base, json={"email": "DEV@example.com", "role": "developer"}, headers=h
    )
    assert added.status_code == 201
    again = await client.post(base, json={"email": dev.email, "role": "viewer"}, headers=h)
    assert again.status_code == 409

    assert (
        await client.patch(f"{base}/{dev.id}", json={"role": "admin"}, headers=h)
    ).status_code == 204
    roles = {m["email"]: m["role"] for m in (await client.get(base, headers=h)).json()}
    assert roles == {tenant.owner.email: "owner", dev.email: "admin"}

    assert (await client.delete(f"{base}/{dev.id}", headers=h)).status_code == 204
    assert (
        await client.get(f"/admin/v1/orgs/{tenant.org_id}", headers=dev.headers)
    ).status_code == 404


async def test_add_unknown_user(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/members",
        json={"email": "ghost@example.com"},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 404


async def test_admin_cannot_grant_or_touch_owner(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    admin = await signup_and_login(app, client, "admin@example.com")
    other = await signup_and_login(app, client, "other@example.com")
    base = f"/admin/v1/orgs/{tenant.org_id}/members"
    await client.post(
        base, json={"email": admin.email, "role": "admin"}, headers=tenant.owner.headers
    )

    grant = await client.post(
        base, json={"email": other.email, "role": "owner"}, headers=admin.headers
    )
    assert grant.status_code == 403
    demote = await client.patch(
        f"{base}/{tenant.owner.id}", json={"role": "viewer"}, headers=admin.headers
    )
    assert demote.status_code == 403
    remove = await client.delete(f"{base}/{tenant.owner.id}", headers=admin.headers)
    assert remove.status_code == 403


async def test_last_owner_is_protected(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    base = f"/admin/v1/orgs/{tenant.org_id}/members/{tenant.owner.id}"
    demote = await client.patch(base, json={"role": "admin"}, headers=tenant.owner.headers)
    assert demote.status_code == 409
    assert demote.json()["error"]["code"] == "last_owner"
    leave = await client.delete(base, headers=tenant.owner.headers)
    assert leave.status_code == 409


async def test_soft_delete_requires_owner_and_hides_org(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant = await create_tenant(app, client, "acme")
    admin = await signup_and_login(app, client, "admin@example.com")
    await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/members",
        json={"email": admin.email, "role": "admin"},
        headers=tenant.owner.headers,
    )
    url = f"/admin/v1/orgs/{tenant.org_id}"
    assert (await client.delete(url, headers=admin.headers)).status_code == 403
    assert (await client.delete(url, headers=tenant.owner.headers)).status_code == 204
    assert (await client.get(url, headers=tenant.owner.headers)).status_code == 404
    assert (await client.get("/admin/v1/orgs", headers=tenant.owner.headers)).json() == []


async def test_platform_admin_can_list_all_orgs(app: FastAPI, client: httpx.AsyncClient) -> None:
    await create_tenant(app, client, "acme")
    root = await signup_and_login(app, client, "root@example.com", platform_admin=True)
    regular = await signup_and_login(app, client, "user@example.com")
    all_orgs = await client.get("/admin/v1/orgs?all=true", headers=root.headers)
    assert [o["slug"] for o in all_orgs.json()] == ["acme"]
    assert all_orgs.json()[0]["role"] is None
    assert (await client.get("/admin/v1/orgs?all=true", headers=regular.headers)).status_code == 403


async def test_mutations_are_audited(
    app: FastAPI, client: httpx.AsyncClient, session: AsyncSession
) -> None:
    tenant = await create_tenant(app, client, "acme")
    await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}", json={"name": "Renamed"}, headers=tenant.owner.headers
    )
    rows = (
        await session.scalars(
            select(AuditLog).where(AuditLog.organization_id.is_not(None)).order_by(AuditLog.id)
        )
    ).all()
    assert [r.action for r in rows] == [
        "organization.create",
        "project.create",
        "organization.update",
    ]
    update = rows[-1]
    assert update.actor_type == "user"
    assert update.actor_id == tenant.owner.id
    assert update.request_id is not None
    assert update.changes == {"name": {"from": "acme", "to": "Renamed"}}
