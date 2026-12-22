"""Row-level security (migration 0008): tenant-scoped sessions see and write only their own
organization's rows, even when a query forgets its filter. Unscoped sessions are unaffected."""

from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, ProgrammingError

from app.core.ids import uuid7
from app.database import tenant_scope
from app.database.models import AuditLog, Organization, Project, RequestLog, RoutingPolicy
from app.database.tenant_scope import tenant_session
from tests.conftest import Tenant, create_api_key, create_tenant

pytestmark = pytest.mark.usefixtures("catalog")


async def _two(app: FastAPI, client: httpx.AsyncClient) -> tuple[Tenant, Tenant]:
    a = await create_tenant(app, client, "alpha")
    b = await create_tenant(app, client, "beta")
    for t in (a, b):
        key = await create_api_key(client, t)
        resp = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key['key']}"},
            json={"model": "mock/echo", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 200
    return a, b


async def test_scoped_session_sees_only_its_tenant(app: FastAPI, client: httpx.AsyncClient) -> None:
    a, b = await _two(app, client)
    org_a = uuid.UUID(a.org_id)
    async with tenant_session(app.state.db.sessionmaker, org_a) as s:
        assert await s.scalar(text("SELECT current_user")) == "modelmesh_tenant"
        projects = (await s.scalars(select(Project.organization_id))).all()
        requests = (await s.scalars(select(RequestLog.organization_id))).all()
        orgs = (await s.scalars(select(Organization.id))).all()
    assert set(projects) == {org_a}
    assert set(requests) == {org_a}
    assert orgs == [org_a]

    async with app.state.db.sessionmaker() as s:  # unscoped: both tenants
        requests = (await s.scalars(select(RequestLog.organization_id))).all()
    assert set(requests) == {org_a, uuid.UUID(b.org_id)}


async def test_scoped_session_cannot_write_another_tenant(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    a, b = await _two(app, client)
    async with tenant_session(app.state.db.sessionmaker, uuid.UUID(a.org_id)) as s:
        s.add(Project(id=uuid7(), organization_id=uuid.UUID(b.org_id), name="evil", slug="evil"))
        with pytest.raises(ProgrammingError, match="row-level security"):
            await s.flush()
        await s.rollback()
        # Updates of another tenant's rows match nothing.
        result = await s.execute(
            update(Project).where(Project.organization_id == uuid.UUID(b.org_id)).values(name="x")
        )
        assert result.rowcount == 0  # type: ignore[attr-defined]
        await s.commit()


async def test_audit_log_is_append_only_for_tenants(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    a, _ = await _two(app, client)
    async with tenant_session(app.state.db.sessionmaker, uuid.UUID(a.org_id)) as s:
        assert (await s.scalars(select(AuditLog.id))).first() is not None
        with pytest.raises(DBAPIError, match="permission denied"):
            await s.execute(update(AuditLog).values(action="tampered"))


async def test_platform_rows_are_readable_but_not_writable(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    a, _ = await _two(app, client)
    async with app.state.db.sessionmaker() as s:  # unscoped: create a platform default
        s.add(
            RoutingPolicy(
                id=uuid7(),
                organization_id=None,
                name="platform-default",
                strategy="priority",
                candidates=[{"model": "mock/echo", "priority": 1}],
            )
        )
        await s.commit()
        platform = (
            await s.scalars(select(RoutingPolicy.id).where(RoutingPolicy.organization_id.is_(None)))
        ).all()
    assert len(platform) == 1
    async with tenant_session(app.state.db.sessionmaker, uuid.UUID(a.org_id)) as s:
        visible = (
            await s.scalars(select(RoutingPolicy.id).where(RoutingPolicy.organization_id.is_(None)))
        ).all()
        assert set(visible) == set(platform)
        result = await s.execute(
            update(RoutingPolicy)
            .where(RoutingPolicy.organization_id.is_(None))
            .values(description="changed")
        )
        assert result.rowcount == 0  # type: ignore[attr-defined]


async def test_unfiltered_query_in_org_request_is_contained(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    a, b = await _two(app, client)
    resp = await client.get(f"/__test/orgs/{a.org_id}/unfiltered-projects", headers=a.owner.headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == [a.project_id]

    # The control: with RLS switched off the same buggy query leaks the other tenant.
    tenant_scope.configure(enabled=False)
    try:
        resp = await client.get(
            f"/__test/orgs/{a.org_id}/unfiltered-projects", headers=a.owner.headers
        )
    finally:
        tenant_scope.configure(enabled=True)
    assert set(resp.json()) == {a.project_id, b.project_id}
