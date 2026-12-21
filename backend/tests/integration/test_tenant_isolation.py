"""Cross-tenant access must be impossible and indistinguishable from "not found"."""

import httpx
import pytest
from fastapi import FastAPI

from app.database.base import Base
from app.database.models import TENANT_SCOPED_TABLES
from tests.conftest import create_api_key, create_tenant


@pytest.fixture
async def two_tenants(app: FastAPI, client: httpx.AsyncClient) -> tuple:  # type: ignore[type-arg]
    a = await create_tenant(app, client, "alpha")
    b = await create_tenant(app, client, "beta")
    b_key = await create_api_key(client, b)
    return a, b, b_key


def _cross_tenant_requests(b_org: str, b_project: str, b_key_id: str, a_user: str) -> list:  # type: ignore[type-arg]
    org = f"/admin/v1/orgs/{b_org}"
    proj = f"{org}/projects/{b_project}"
    return [
        ("GET", org, None),
        ("PATCH", org, {"name": "pwned"}),
        ("DELETE", org, None),
        ("GET", f"{org}/members", None),
        ("POST", f"{org}/members", {"email": "owner@alpha.example.com", "role": "owner"}),
        ("PATCH", f"{org}/members/{a_user}", {"role": "owner"}),
        ("GET", f"{org}/projects", None),
        ("POST", f"{org}/projects", {"name": "evil"}),
        ("GET", proj, None),
        ("PATCH", proj, {"name": "pwned"}),
        ("POST", f"{proj}/archive", None),
        ("GET", f"{proj}/api-keys", None),
        ("POST", f"{proj}/api-keys", {"name": "steal"}),
        ("POST", f"{proj}/api-keys/{b_key_id}/revoke", None),
    ]


async def test_user_of_one_org_cannot_reach_another(
    client: httpx.AsyncClient,
    two_tenants: tuple,  # type: ignore[type-arg]
) -> None:
    a, b, b_key = two_tenants
    for method, url, body in _cross_tenant_requests(
        b.org_id, b.project_id, b_key["id"], str(a.owner.id)
    ):
        resp = await client.request(method, url, json=body, headers=a.owner.headers)
        assert resp.status_code == 404, (method, url, resp.status_code, resp.text)


async def test_resources_of_other_org_not_reachable_through_own_org_path(
    client: httpx.AsyncClient,
    two_tenants: tuple,  # type: ignore[type-arg]
) -> None:
    a, b, b_key = two_tenants
    own_org = f"/admin/v1/orgs/{a.org_id}"
    for method, url, body in [
        ("GET", f"{own_org}/projects/{b.project_id}", None),
        ("PATCH", f"{own_org}/projects/{b.project_id}", {"name": "x"}),
        ("POST", f"{own_org}/projects/{b.project_id}/archive", None),
        ("GET", f"{own_org}/projects/{b.project_id}/api-keys", None),
        ("POST", f"{own_org}/projects/{b.project_id}/api-keys", {"name": "x"}),
        ("POST", f"{own_org}/projects/{a.project_id}/api-keys/{b_key['id']}/revoke", None),
        ("POST", f"{own_org}/projects/{b.project_id}/api-keys/{b_key['id']}/revoke", None),
    ]:
        resp = await client.request(method, url, json=body, headers=a.owner.headers)
        assert resp.status_code == 404, (method, url, resp.status_code, resp.text)

    # B's resources are untouched.
    key_list = await client.get(
        f"/admin/v1/orgs/{b.org_id}/projects/{b.project_id}/api-keys", headers=b.owner.headers
    )
    assert key_list.json()["data"][0]["revoked_at"] is None


async def test_org_listing_only_shows_own_orgs(
    client: httpx.AsyncClient,
    two_tenants: tuple,  # type: ignore[type-arg]
) -> None:
    a, _, _ = two_tenants
    orgs = (await client.get("/admin/v1/orgs", headers=a.owner.headers)).json()
    assert [o["slug"] for o in orgs] == ["alpha"]


async def test_api_key_principal_is_bound_to_its_tenant(
    client: httpx.AsyncClient,
    two_tenants: tuple,  # type: ignore[type-arg]
) -> None:
    _, b, b_key = two_tenants
    resp = await client.get("/__test/whoami", headers={"Authorization": f"Bearer {b_key['key']}"})
    assert resp.json()["organization_id"] == b.org_id


def test_tenant_scoped_tables_carry_organization_id() -> None:
    for name in TENANT_SCOPED_TABLES:
        table = Base.metadata.tables[name]
        assert "organization_id" in table.c, name
        assert not table.c.organization_id.nullable, name


def test_every_table_with_organization_id_is_classified() -> None:
    # Tables with a nullable organization_id are platform-or-tenant (e.g. audit_logs).
    unclassified = {
        t.name
        for t in Base.metadata.sorted_tables
        if "organization_id" in t.c
        and not t.c.organization_id.nullable
        and t.name not in TENANT_SCOPED_TABLES
    }
    assert unclassified == set()
