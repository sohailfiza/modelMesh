"""Budget reservation protocol against real Redis/Postgres, and enforcement through the gateway."""

from __future__ import annotations

import asyncio
import math
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select

from app.budgets.maintenance import expire_reservations, reconcile_budgets
from app.budgets.manager import BudgetExceededError, BudgetManager, BudgetSpec
from app.database.models import AuditLog, BudgetAlert, BudgetReservation, Organization
from tests.conftest import Tenant
from tests.integration.test_gateway import chat, create_policy, setup

pytestmark = pytest.mark.usefixtures("catalog")


async def create_budget(client: httpx.AsyncClient, tenant: Tenant, **body: Any) -> dict[str, Any]:
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/budgets",
        json={"scope_type": "project", "scope_id": tenant.project_id, "period": "monthly", **body},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


def manager(app: FastAPI) -> BudgetManager:
    m: BudgetManager = app.state.gateway.admission.budgets
    return m


def spec_for(tenant: Tenant, limit: str, *, hard: bool = True) -> BudgetSpec:
    return BudgetSpec(
        id=uuid.uuid4(),
        organization_id=uuid.UUID(tenant.org_id),
        scope_type="project",
        scope_id=uuid.UUID(tenant.project_id),
        period="monthly",
        limit_usd=Decimal(limit),
        warn_thresholds=(Decimal("0.5"),),
        hard_limit=hard,
    )


async def test_concurrent_reservations_never_overspend(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, _ = await setup(app, client)
    spec = spec_for(tenant, "1.00")
    m = manager(app)

    async def reserve() -> bool:
        try:
            await m.reserve(
                request_id=uuid.uuid4(),
                organization_id=spec.organization_id,
                budgets=[spec],
                amount=Decimal("0.10"),
                ttl_s=60,
                fail_open=False,
            )
        except BudgetExceededError:
            return False
        return True

    results = await asyncio.gather(*(reserve() for _ in range(50)))
    assert sum(results) == 10  # exactly limit / amount, never more
    state = await m.live_state(spec)
    assert state == (Decimal(0), Decimal("1.00"))


async def test_settle_charges_actual_and_reports_thresholds(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, _ = await setup(app, client)
    spec = spec_for(tenant, "1.00")
    m = manager(app)
    resv = await m.reserve(
        request_id=uuid.uuid4(),
        organization_id=spec.organization_id,
        budgets=[spec],
        amount=Decimal("0.80"),
        ttl_s=60,
        fail_open=False,
    )
    assert await m.adjust(resv, Decimal("0.90"))  # pricier fallback
    assert not await m.adjust(resv, Decimal("1.50"))  # would exceed the hard limit
    await m.settle(resv, Decimal("0.60"))
    assert resv.status == "settled"
    assert [c.threshold for c in resv.crossings] == [Decimal("0.5")]
    assert await m.live_state(spec) == (Decimal("0.60"), Decimal(0))
    # The same threshold is reported once per period.
    resv2 = await m.reserve(
        request_id=uuid.uuid4(),
        organization_id=spec.organization_id,
        budgets=[spec],
        amount=Decimal("0.10"),
        ttl_s=60,
        fail_open=False,
    )
    assert resv2.warnings
    assert resv2.warnings[0].used_ratio == Decimal("0.600")
    await m.settle(resv2, None)
    assert resv2.status == "released"
    assert resv2.crossings == []


async def test_expired_reservations_are_reaped(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, _ = await setup(app, client)
    spec = spec_for(tenant, "1.00")
    m = manager(app)
    request_id = uuid.uuid4()
    await m.reserve(
        request_id=request_id,
        organization_id=spec.organization_id,
        budgets=[spec],
        amount=Decimal("0.40"),
        ttl_s=-1,  # already expired: simulates a worker that died mid-request
        fail_open=False,
    )
    assert await m.live_state(spec) == (Decimal(0), Decimal("0.40"))
    assert await expire_reservations(m, app.state.db.sessionmaker) == 1
    assert await m.live_state(spec) == (Decimal(0), Decimal(0))
    async with app.state.db.sessionmaker() as s:
        row = await s.get(BudgetReservation, request_id)
        assert row is not None
        assert row.status == "expired"
        assert row.estimated_cost == Decimal("0.40")


async def test_gateway_records_spend_and_denies_when_exhausted(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    # mock/lorem ($0.15 / $0.60 per M) answers with exactly max_tokens tokens, so each request
    # costs about its worst-case reservation: ~$0.0006 at max_tokens=1000. Two fit in $0.0013.
    budget = await create_budget(client, tenant, limit_usd="0.0013", warn_thresholds=["0.5"])
    first = await chat(client, headers, model="mock/lorem", max_tokens=1000)
    assert first.status_code == 200, first.text
    status = await client.get(
        f"/admin/v1/orgs/{tenant.org_id}/budgets/{budget['id']}/status",
        headers=tenant.owner.headers,
    )
    assert status.status_code == 200
    data = status.json()
    assert data["source"] == "redis"
    assert Decimal(data["spent_usd"]) >= Decimal(first.json()["modelmesh"]["cost_usd"])
    assert Decimal(data["spent_usd"]) - Decimal(first.json()["modelmesh"]["cost_usd"]) < Decimal(
        "0.000001"
    )  # micro-USD rounding only
    assert Decimal(data["reserved_usd"]) == 0

    second = await chat(client, headers, model="mock/lorem", max_tokens=1000)
    assert second.status_code == 200
    denied = await chat(client, headers, model="mock/lorem", max_tokens=1000)
    assert denied.status_code == 402
    err = denied.json()["error"]
    assert err["type"] == "budget_exceeded_error"
    assert "max_tokens" in err["message"]
    # A smaller request still fits in what is left (the reservation is a worst case).
    small = await chat(client, headers, model="mock/lorem", max_tokens=50)
    assert small.status_code == 200
    async with app.state.db.sessionmaker() as s:
        rows = (await s.scalars(select(BudgetReservation))).all()
        assert rows
        assert all(r.status == "settled" for r in rows)
        alerts = (await s.scalars(select(BudgetAlert))).all()
        assert [a.threshold for a in alerts] == [Decimal("0.5")]
        audit = (
            await s.scalars(select(AuditLog).where(AuditLog.action == "budget.threshold_crossed"))
        ).all()
        assert len(audit) == 1
    final = await client.get(
        f"/admin/v1/orgs/{tenant.org_id}/budgets/{budget['id']}/status",
        headers=tenant.owner.headers,
    )
    assert Decimal(final.json()["spent_usd"]) <= Decimal("0.0013")  # never overspent


async def test_budget_warning_header(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    await create_budget(
        client, tenant, limit_usd="0.00001", warn_thresholds=["0.01"], hard_limit=False
    )
    first = await chat(client, headers, model="mock/echo")
    assert first.status_code == 200
    assert "X-ModelMesh-Budget-Warning" not in first.headers  # nothing spent yet
    second = await chat(client, headers, model="mock/echo")
    assert second.status_code == 200  # soft budget: never blocks
    assert second.headers["X-ModelMesh-Budget-Warning"].startswith("project/monthly used=")


async def test_budget_aware_fallback_uses_cheaper_candidate(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    await create_policy(
        client,
        tenant,
        name="premium",
        strategy="priority",
        candidates=[
            {"model": "mock/down", "priority": 10},  # $1 / $2 per M: too pricey for the budget
            {"model": "mock/echo", "priority": 1},
        ],
    )
    # Fits mock/echo's worst case (~$0.00040) but not mock/down's (~$0.0020).
    await create_budget(client, tenant, limit_usd="0.001")
    resp = await chat(client, headers, model="premium", max_tokens=1000)
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"] == "mock/echo"
    detail = await client.get(
        f"/admin/v1/orgs/{tenant.org_id}/requests/{resp.json()['modelmesh']['request_id']}",
        headers=tenant.owner.headers,
    )
    assert [a["outcome"] for a in detail.json()["attempts"]] == ["skipped_budget", "success"]


async def test_redis_down_fails_closed_unless_org_opts_out(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, headers = await setup(app, client)
    await create_budget(client, tenant, limit_usd="10")
    m = manager(app)

    async def down(*args: object, **kwargs: object) -> Any:
        raise RedisConnectionError("redis down")

    monkeypatch.setattr(m, "_reserve", down)
    resp = await chat(client, headers, model="mock/echo")
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "budget_unavailable"

    async with app.state.db.sessionmaker() as s:
        org = await s.get(Organization, uuid.UUID(tenant.org_id))
        assert org is not None
        org.settings = {**org.settings, "budget_fail_open": True}
        await s.commit()
    app.state.gateway.admission.invalidate()
    assert (await chat(client, headers, model="mock/echo")).status_code == 200


async def test_seed_and_reconcile_from_usage_records(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    budget = await create_budget(client, tenant, limit_usd="5")
    for _ in range(3):
        assert (await chat(client, headers, model="mock/echo")).status_code == 200
    m = manager(app)
    async with app.state.db.sessionmaker() as s:
        from app.database.models import BudgetAllocation

        row = await s.get(BudgetAllocation, uuid.UUID(budget["id"]))
        assert row is not None
        spec = BudgetSpec.from_row(row)
    live = await m.live_state(spec)
    assert live is not None
    # Simulate Redis losing the counters; the next request re-seeds from Postgres.
    await app.state.redis.client.delete(m.budget_key(spec.id, "m" + m.now().strftime("%Y%m")))
    assert (await chat(client, headers, model="mock/echo")).status_code == 200
    reseeded = await m.live_state(spec)
    assert reseeded is not None
    db_total = await m.spent_from_db(spec, m.now())
    # Redis charges are rounded up to whole micro-USD (never under-counted): at most one
    # micro-USD above the exact sum for the seed and for each request settled since.
    assert db_total <= reseeded[0] <= db_total + Decimal("0.000002")
    # Drift is corrected by reconciliation.
    await app.state.redis.client.hset(
        m.budget_key(spec.id, "m" + m.now().strftime("%Y%m")), "spent", 999
    )
    assert await reconcile_budgets(m, app.state.db.sessionmaker) == 1
    fixed = await m.live_state(spec)
    assert fixed is not None
    assert fixed[0] == Decimal(math.ceil(db_total * 1_000_000)) / 1_000_000


async def test_budget_admin_validation_and_isolation(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, _ = await setup(app, client, "acme")
    other, _ = await setup(app, client, "globex")
    budget = await create_budget(client, tenant, limit_usd="5")
    dup = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/budgets",
        json={
            "scope_type": "project",
            "scope_id": tenant.project_id,
            "period": "monthly",
            "limit_usd": "9",
        },
        headers=tenant.owner.headers,
    )
    assert dup.status_code == 409
    foreign = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/budgets",
        json={
            "scope_type": "project",
            "scope_id": other.project_id,
            "period": "daily",
            "limit_usd": "1",
        },
        headers=tenant.owner.headers,
    )
    assert foreign.status_code == 400
    peek = await client.get(
        f"/admin/v1/orgs/{tenant.org_id}/budgets/{budget['id']}", headers=other.owner.headers
    )
    assert peek.status_code == 404
    cross = await client.get(
        f"/admin/v1/orgs/{other.org_id}/budgets/{budget['id']}", headers=other.owner.headers
    )
    assert cross.status_code == 404
    patched = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}/budgets/{budget['id']}",
        json={"limit_usd": "7", "warn_thresholds": ["0.9", "0.5"]},
        headers=tenant.owner.headers,
    )
    assert patched.status_code == 200
    assert Decimal(patched.json()["limit_usd"]) == 7
    assert [Decimal(t) for t in patched.json()["warn_thresholds"]] == [
        Decimal("0.5"),
        Decimal("0.9"),
    ]
    deleted = await client.delete(
        f"/admin/v1/orgs/{tenant.org_id}/budgets/{budget['id']}", headers=tenant.owner.headers
    )
    assert deleted.status_code == 204


async def test_maintenance_loop_reaps_in_the_background(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    from app.budgets.maintenance import MaintenanceLoop

    tenant, _ = await setup(app, client)
    spec = spec_for(tenant, "1.00")
    m = manager(app)
    await m.reserve(
        request_id=uuid.uuid4(),
        organization_id=spec.organization_id,
        budgets=[spec],
        amount=Decimal("0.25"),
        ttl_s=-1,
        fail_open=False,
    )
    loop = MaintenanceLoop(
        m, app.state.db.sessionmaker, reaper_interval_s=0.05, reconcile_interval_s=0.05
    )
    loop.start()
    try:
        for _ in range(100):
            if await m.live_state(spec) == (Decimal(0), Decimal(0)):
                break
            await asyncio.sleep(0.05)
    finally:
        await loop.stop()
    assert await m.live_state(spec) == (Decimal(0), Decimal(0))
