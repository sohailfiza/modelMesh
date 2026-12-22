"""System health snapshot and the organization audit log (dashboard read endpoints)."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from app.core.time import utcnow
from app.database.models import Job
from tests.conftest import create_api_key, create_tenant, signup_and_login
from tests.integration.test_projects_and_keys import add_member

pytestmark = pytest.mark.usefixtures("catalog")


async def test_system_health_reports_live_state(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    key = await create_api_key(client, t)
    for _ in range(3):
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "mock/echo", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {key['key']}"},
        )
        assert resp.status_code == 200, resp.text
    app.state.gateway.stats.clear_cache()

    resp = await client.get("/admin/v1/system/health", headers=t.owner.headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ready"
    assert body["checks"]["database"]["status"] == "ok"
    models = {m["ref"]: m for m in body["models"]}
    echo = models["mock/echo"]
    assert echo["circuit"] == "closed"
    assert echo["calls"] == 3
    assert echo["errors"] == 0
    assert echo["success_rate"] == 1.0
    assert echo["provider_configured"] is True
    # A model with no traffic reports zeros and nulls, never invented figures.
    idle = next(m for ref, m in models.items() if ref != "mock/echo" and m["calls"] == 0)
    assert idle["success_rate"] is None
    assert idle["latency_p50_ms"] is None
    assert body["jobs"]["recent_failures"] is None  # not a platform admin


async def test_job_failures_visible_to_platform_admins_only(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    async with app.state.db.sessionmaker() as s:
        s.add(
            Job(
                kind="evaluation.run",
                status="failed",
                attempts=5,
                last_error="boom",
                finished_at=utcnow(),
            )
        )
        s.add(Job(kind="evaluation.run", status="queued"))
        await s.commit()

    user = await signup_and_login(app, client, "dev@acme.example.com")
    admin = await signup_and_login(app, client, "root@platform.example.com", platform_admin=True)

    jobs = (await client.get("/admin/v1/system/health", headers=user.headers)).json()["jobs"]
    assert jobs["queued"] == 1
    assert jobs["last_24h"]["failed"] == 1
    assert jobs["by_kind"] == [
        {
            "kind": "evaluation.run",
            "succeeded": 0,
            "failed": 1,
            "last_finished_at": jobs["by_kind"][0]["last_finished_at"],
        }
    ]
    assert jobs["recent_failures"] is None

    jobs = (await client.get("/admin/v1/system/health", headers=admin.headers)).json()["jobs"]
    assert [f["last_error"] for f in jobs["recent_failures"]] == ["boom"]


async def test_system_health_requires_authentication(client: httpx.AsyncClient) -> None:
    assert (await client.get("/admin/v1/system/health")).status_code == 401


async def test_audit_log_listing_filters_and_isolation(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    acme = await create_tenant(app, client, "acme")
    other = await create_tenant(app, client, "globex")
    for _ in range(2):
        await create_api_key(client, acme)
    url = f"/admin/v1/orgs/{acme.org_id}/audit-logs"

    resp = await client.get(url, headers=acme.owner.headers)
    assert resp.status_code == 200, resp.text
    entries = resp.json()["data"]
    actions = [e["action"] for e in entries]
    # Newest first.
    assert actions[:2] == ["api_key.create", "api_key.create"]
    assert "organization.create" in actions
    assert "project.create" in actions
    assert all(e["actor_email"] == acme.owner.email for e in entries)
    # Nothing from the other tenant.
    assert all(e["target_id"] != other.org_id for e in entries)

    resp = await client.get(url, params={"action": "api_key."}, headers=acme.owner.headers)
    assert [e["action"] for e in resp.json()["data"]] == ["api_key.create"] * 2
    # A LIKE wildcard in the filter is matched literally.
    resp = await client.get(url, params={"action": "%"}, headers=acme.owner.headers)
    assert resp.json()["data"] == []

    page = await client.get(url, params={"limit": 1}, headers=acme.owner.headers)
    first = page.json()
    assert len(first["data"]) == 1
    assert first["next_cursor"]
    page2 = await client.get(
        url, params={"limit": 1, "cursor": first["next_cursor"]}, headers=acme.owner.headers
    )
    assert page2.json()["data"][0]["id"] != first["data"][0]["id"]

    # Cross-tenant and insufficient roles are refused.
    resp = await client.get(url, headers=other.owner.headers)
    assert resp.status_code in (403, 404)
    viewer = await signup_and_login(app, client, "viewer@acme.example.com")
    await add_member(client, acme, viewer.email, "viewer")
    assert (await client.get(url, headers=viewer.headers)).status_code == 403
