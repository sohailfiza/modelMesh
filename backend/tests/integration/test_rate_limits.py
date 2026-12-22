"""Rate limiting against real Redis, end to end through the gateway, and the Redis-outage path."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.redis import RedisClient
from app.rate_limiting.limiter import LimitExceededError, RateLimiter, ScopeLimits
from tests.conftest import Tenant
from tests.integration.test_gateway import chat, setup

pytestmark = pytest.mark.usefixtures("catalog")


async def put_limits(
    client: httpx.AsyncClient, tenant: Tenant, *limits: dict[str, Any]
) -> httpx.Response:
    return await client.put(
        f"/admin/v1/orgs/{tenant.org_id}/limits",
        json={"limits": list(limits)},
        headers=tenant.owner.headers,
    )


def scopes(**limits: int) -> list[ScopeLimits]:
    return [ScopeLimits("project", f"p:{uuid.uuid4()}", **limits)]


async def test_redis_limiter_rpm_and_no_partial_increment(redis: RedisClient) -> None:
    limiter = RateLimiter(redis)
    org = ScopeLimits("organization", f"o:{uuid.uuid4()}", rpm=100)
    project = ScopeLimits("project", f"p:{uuid.uuid4()}", rpm=2)
    await limiter.admit([org, project], member="a", tokens=0)
    await limiter.admit([org, project], member="b", tokens=0)
    with pytest.raises(LimitExceededError) as exc:
        await limiter.admit([org, project], member="c", tokens=0)
    assert exc.value.scope_type == "project"
    assert exc.value.kind == "rpm"
    assert exc.value.retry_after_s is not None
    assert exc.value.retry_after_s >= 1
    # The org counter saw only the two admitted requests.
    for i in range(98):
        await limiter.admit([org], member=f"x{i}", tokens=0)
    with pytest.raises(LimitExceededError):
        await limiter.admit([org], member="y", tokens=0)


async def test_redis_limiter_tpm_settlement_and_concurrency(redis: RedisClient) -> None:
    limiter = RateLimiter(redis)
    s = scopes(tpm=1000, max_concurrent=1)
    first = await limiter.admit(s, member="a", tokens=900)
    with pytest.raises(LimitExceededError) as exc:
        await limiter.admit(s, member="b", tokens=50)
    assert exc.value.kind in ("tpm", "concurrency")
    await limiter.settle(first, actual_tokens=100)  # frees the lease, refunds 800 tokens
    second = await limiter.admit(s, member="b", tokens=800)
    assert second.backend == "redis"
    with pytest.raises(LimitExceededError) as over:
        await limiter.admit(scopes(tpm=10), member="z", tokens=11)
    assert over.value.oversize
    assert over.value.retry_after_s is None


async def test_concurrent_admissions_never_exceed_the_limit(redis: RedisClient) -> None:
    limiter = RateLimiter(redis)
    s = scopes(rpm=25)

    async def one(i: int) -> bool:
        try:
            await limiter.admit(s, member=str(i), tokens=0)
        except LimitExceededError:
            return False
        return True

    results = await asyncio.gather(*(one(i) for i in range(100)))
    assert sum(results) == 25


async def test_gateway_enforces_project_rpm_with_retry_after(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    resp = await put_limits(
        client, tenant, {"scope_type": "project", "scope_id": tenant.project_id, "rpm": 2}
    )
    assert resp.status_code == 200, resp.text
    assert [r["scope_type"] for r in resp.json()] == ["project"]
    assert (await chat(client, headers, model="mock/echo")).status_code == 200
    assert (await chat(client, headers, model="mock/echo")).status_code == 200
    third = await chat(client, headers, model="mock/echo")
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rpm_exceeded"
    assert int(third.headers["Retry-After"]) >= 1


async def test_gateway_concurrency_lease_is_released(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    await put_limits(client, tenant, {"scope_type": "organization", "max_concurrent": 1})
    for _ in range(3):  # sequential requests each release their lease
        assert (await chat(client, headers, model="mock/echo")).status_code == 200
    # Overlapping requests compete for the single lease (mock/slow takes ~300 ms).
    results = await asyncio.gather(*(chat(client, headers, model="mock/slow") for _ in range(4)))
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 429, 429, 429]
    blocked = next(r for r in results if r.status_code == 429)
    assert blocked.json()["error"]["code"] == "concurrency_exceeded"
    assert (await chat(client, headers, model="mock/echo")).status_code == 200


async def test_tpm_oversize_request_is_explained(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    await put_limits(
        client, tenant, {"scope_type": "project", "scope_id": tenant.project_id, "tpm": 100}
    )
    resp = await chat(client, headers, model="mock/echo", max_tokens=500)
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "tpm_exceeded"
    assert "Lower max_tokens" in resp.json()["error"]["message"]
    assert "Retry-After" not in resp.headers


async def test_end_user_default_limit_is_per_user(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    await put_limits(client, tenant, {"scope_type": "end_user", "rpm": 1})
    assert (await chat(client, headers, model="mock/echo", user="alice")).status_code == 200
    assert (await chat(client, headers, model="mock/echo", user="alice")).status_code == 429
    assert (await chat(client, headers, model="mock/echo", user="bob")).status_code == 200
    assert (await chat(client, headers, model="mock/echo")).status_code == 200  # no end user


async def test_limits_admin_validation_and_isolation(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, _ = await setup(app, client, "acme")
    other, _ = await setup(app, client, "globex")
    foreign = await put_limits(
        client, tenant, {"scope_type": "project", "scope_id": other.project_id, "rpm": 1}
    )
    assert foreign.status_code == 400
    assert foreign.json()["error"]["code"] == "unknown_scope"
    dup = await put_limits(
        client,
        tenant,
        {"scope_type": "organization", "rpm": 1},
        {"scope_type": "organization", "rpm": 2},
    )
    assert dup.status_code == 400
    missing = await put_limits(client, tenant, {"scope_type": "project", "rpm": 1})
    assert missing.status_code == 422
    resp = await client.get(f"/admin/v1/orgs/{tenant.org_id}/limits", headers=other.owner.headers)
    assert resp.status_code == 404  # another tenant cannot read these limits


async def test_global_limits_require_platform_admin(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    from tests.conftest import signup_and_login

    tenant, headers = await setup(app, client)
    denied = await client.put(
        "/admin/v1/limits/global", json={"rpm": 1}, headers=tenant.owner.headers
    )
    assert denied.status_code == 403
    admin = await signup_and_login(app, client, "root@example.com", platform_admin=True)
    ok = await client.put("/admin/v1/limits/global", json={"rpm": 1}, headers=admin.headers)
    assert ok.status_code == 200
    assert ok.json()["rpm"] == 1
    assert (await chat(client, headers, model="mock/echo")).status_code == 200
    assert (await chat(client, headers, model="mock/echo")).status_code == 429
    cleared = await client.put("/admin/v1/limits/global", json={}, headers=admin.headers)
    assert cleared.status_code == 200
    assert cleared.json() is None


async def test_limits_fall_back_to_per_process_when_redis_is_down(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, headers = await setup(app, client)
    await put_limits(
        client, tenant, {"scope_type": "project", "scope_id": tenant.project_id, "rpm": 1}
    )
    assert (await chat(client, headers, model="mock/echo")).status_code == 200  # warm caches

    limiter = app.state.gateway.admission.limiter

    async def down(*args: object, **kwargs: object) -> tuple[int, int]:
        raise RedisConnectionError("redis down")

    monkeypatch.setattr(limiter._redis, "admit", down)
    first = await chat(client, headers, model="mock/echo")
    second = await chat(client, headers, model="mock/echo")
    assert first.status_code == 200  # local counter starts fresh
    assert second.status_code == 429  # ...and still enforces the limit per process
