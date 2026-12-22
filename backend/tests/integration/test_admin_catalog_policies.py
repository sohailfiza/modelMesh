from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from tests.conftest import create_tenant, signup_and_login

pytestmark = pytest.mark.usefixtures("catalog")

NEW_MODEL: dict[str, Any] = {
    "provider": "mock",
    "name": "custom",
    "provider_model_id": "echo",
    "capabilities": ["chat", "streaming"],
    "context_window": 16000,
    "max_output_tokens": 2000,
    "pricing": {"input_per_mtok": "1.5", "output_per_mtok": "6", "notes": "test"},
}


async def test_catalog_reads_are_open_writes_need_platform_admin(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant = await create_tenant(app, client, "acme")
    providers = await client.get("/admin/v1/providers", headers=tenant.owner.headers)
    assert providers.status_code == 200
    by_slug = {p["slug"]: p for p in providers.json()}
    assert by_slug["mock"]["configured"] is True
    assert by_slug["openai"]["configured"] is False
    assert "api_key" not in str(providers.json()).lower()
    models = await client.get("/admin/v1/models", headers=tenant.owner.headers)
    assert {m["ref"] for m in models.json()} >= {"mock/echo", "mock/down"}
    denied = await client.post("/admin/v1/models", json=NEW_MODEL, headers=tenant.owner.headers)
    assert denied.status_code == 403
    assert (await client.get("/admin/v1/models")).status_code == 401


async def test_create_model_and_version_prices(app: FastAPI, client: httpx.AsyncClient) -> None:
    admin = await signup_and_login(app, client, "root@platform.example.com", platform_admin=True)
    created = await client.post("/admin/v1/models", json=NEW_MODEL, headers=admin.headers)
    assert created.status_code == 201, created.text
    model = created.json()
    assert model["ref"] == "mock/custom"
    assert model["pricing"]["version"] == 1
    assert model["default_max_output_tokens"] == 2000
    dup = await client.post("/admin/v1/models", json=NEW_MODEL, headers=admin.headers)
    assert (dup.status_code, dup.json()["error"]["code"]) == (409, "model_exists")

    new_price = await client.post(
        f"/admin/v1/models/{model['id']}/pricing",
        json={
            "input_per_mtok": "1.0",
            "output_per_mtok": "4.0",
            "source_url": "https://example.com/pricing",
        },
        headers=admin.headers,
    )
    assert new_price.status_code == 201, new_price.text
    assert new_price.json()["version"] == 2
    history = (
        await client.get(f"/admin/v1/models/{model['id']}/pricing", headers=admin.headers)
    ).json()
    assert [p["version"] for p in history] == [2, 1]
    assert history[1]["effective_to"] is not None
    assert history[0]["effective_to"] is None
    past = await client.post(
        f"/admin/v1/models/{model['id']}/pricing",
        json={
            "input_per_mtok": "1",
            "output_per_mtok": "1",
            "effective_from": "2020-01-01T00:00:00Z",
        },
        headers=admin.headers,
    )
    assert past.status_code == 400
    bad_url = await client.post(
        f"/admin/v1/models/{model['id']}/pricing",
        json={"input_per_mtok": "1", "output_per_mtok": "1", "source_url": "http://insecure"},
        headers=admin.headers,
    )
    assert bad_url.status_code == 422

    disabled = await client.patch(
        f"/admin/v1/models/{model['id']}", json={"status": "disabled"}, headers=admin.headers
    )
    assert disabled.json()["status"] == "disabled"
    invalid = await client.patch(
        f"/admin/v1/models/{model['id']}", json={"max_output_tokens": 99_999}, headers=admin.headers
    )
    assert invalid.status_code == 400


async def test_new_price_is_used_by_the_gateway(app: FastAPI, client: httpx.AsyncClient) -> None:
    from tests.integration.test_gateway import chat, setup

    admin = await signup_and_login(app, client, "root@platform.example.com", platform_admin=True)
    model = (await client.post("/admin/v1/models", json=NEW_MODEL, headers=admin.headers)).json()
    _, headers = await setup(app, client)
    first = (await chat(client, headers, model="mock/custom")).json()["modelmesh"]["cost_usd"]
    await client.post(
        f"/admin/v1/models/{model['id']}/pricing",
        json={"input_per_mtok": "15", "output_per_mtok": "60"},
        headers=admin.headers,
    )
    second = (await chat(client, headers, model="mock/custom")).json()["modelmesh"]["cost_usd"]
    assert float(second) == pytest.approx(float(first) * 10)


async def test_routing_policy_crud_and_validation(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    base = f"/admin/v1/orgs/{tenant.org_id}/routing-policies"
    body = {"name": "fast", "strategy": "priority", "candidates": [{"model": "mock/echo"}]}
    created = await client.post(base, json=body, headers=tenant.owner.headers)
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    assert created.json()["version"] == 1
    dup = await client.post(base, json=body, headers=tenant.owner.headers)
    assert (dup.status_code, dup.json()["error"]["code"]) == (409, "policy_exists")
    unknown = await client.post(
        base,
        json={**body, "name": "x", "candidates": [{"model": "mock/nope"}]},
        headers=tenant.owner.headers,
    )
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (400, "unknown_model")
    reserved = await client.post(base, json={**body, "name": "auto"}, headers=tenant.owner.headers)
    assert reserved.status_code == 422
    dupe_candidates = await client.post(
        base,
        json={**body, "name": "y", "candidates": [{"model": "mock/echo"}, {"model": "mock/echo"}]},
        headers=tenant.owner.headers,
    )
    assert dupe_candidates.status_code == 422
    updated = await client.put(
        f"{base}/{pid}",
        json={**body, "strategy": "lowest_cost", "candidates": [{"model": "mock/lorem"}]},
        headers=tenant.owner.headers,
    )
    assert updated.json()["version"] == 2
    assert updated.json()["strategy"] == "lowest_cost"
    listed = await client.get(base, headers=tenant.owner.headers)
    assert [p["name"] for p in listed.json()] == ["fast"]
    deleted = await client.delete(f"{base}/{pid}", headers=tenant.owner.headers)
    assert deleted.status_code == 204
    assert (await client.get(f"{base}/{pid}", headers=tenant.owner.headers)).status_code == 404


async def test_project_policy_overrides_org_policy(app: FastAPI, client: httpx.AsyncClient) -> None:
    from tests.conftest import create_api_key
    from tests.integration.test_gateway import chat

    tenant = await create_tenant(app, client, "acme")
    base = f"/admin/v1/orgs/{tenant.org_id}/routing-policies"
    await client.post(
        base,
        json={"name": "default", "strategy": "priority", "candidates": [{"model": "mock/echo"}]},
        headers=tenant.owner.headers,
    )
    key = await create_api_key(client, tenant)
    headers = {"Authorization": f"Bearer {key['key']}"}
    assert (await chat(client, headers, model="auto")).json()["model"] == "mock/echo"
    await client.post(
        base,
        json={
            "name": "default",
            "project_id": tenant.project_id,
            "strategy": "priority",
            "candidates": [{"model": "mock/json"}],
        },
        headers=tenant.owner.headers,
    )
    assert (await chat(client, headers, model="auto")).json()["model"] == "mock/json"


async def test_platform_policies(app: FastAPI, client: httpx.AsyncClient) -> None:
    from tests.integration.test_gateway import chat, setup

    admin = await signup_and_login(app, client, "root@platform.example.com", platform_admin=True)
    tenant, headers = await setup(app, client)
    body = {"name": "house", "strategy": "priority", "candidates": [{"model": "mock/lorem"}]}
    assert (
        await client.post("/admin/v1/routing-policies", json=body, headers=tenant.owner.headers)
    ).status_code == 403
    created = await client.post("/admin/v1/routing-policies", json=body, headers=admin.headers)
    assert created.status_code == 201
    resp = await chat(client, headers, model="house")
    assert resp.json()["model"] == "mock/lorem"
    assert resp.json()["modelmesh"]["route"]["policy"] == "house"


async def test_simulate_routing(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/routing-policies",
        json={
            "name": "cheap",
            "strategy": "lowest_cost",
            "candidates": [{"model": "mock/json"}, {"model": "mock/echo"}, {"model": "mock/down"}],
        },
        headers=tenant.owner.headers,
    )
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/routing/simulate",
        json={
            "project_id": tenant.project_id,
            "request": {"model": "cheap", "messages": [{"role": "user", "content": "hi"}]},
        },
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 200, resp.text
    decision = resp.json()["decision"]
    assert [c["model"] for c in decision["candidates"]] == ["mock/echo", "mock/json", "mock/down"]
    assert decision["strategy"] == "lowest_cost"


async def test_access_policy_get_put(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    url = f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}/access-policy"
    default = (await client.get(url, headers=tenant.owner.headers)).json()
    assert default["allowed_models"] is None
    assert default["id"] is None
    put = await client.put(
        url,
        json={"denied_providers": ["openai"], "max_cost_per_request_usd": "0.5"},
        headers=tenant.owner.headers,
    )
    assert put.status_code == 200
    again = (await client.get(url, headers=tenant.owner.headers)).json()
    assert again["denied_providers"] == ["openai"]
    assert again["max_cost_per_request_usd"] == "0.5000000000"
