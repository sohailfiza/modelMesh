"""Usage records, /v1/usage, admin analytics and pricing recalculation."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.core.time import utcnow
from app.database.models import (
    AuditLog,
    LLMModel,
    ModelPricing,
    Provider,
    RequestLog,
    UsageRecord,
)
from tests.conftest import create_api_key, signup_and_login
from tests.integration.test_gateway import chat, create_policy, setup

pytestmark = pytest.mark.usefixtures("catalog")


async def test_usage_record_per_billed_call(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, headers = await setup(app, client)
    resp = await chat(client, headers, model="mock/echo")
    request_id = uuid.UUID(resp.json()["modelmesh"]["request_id"])
    async with app.state.db.sessionmaker() as s:
        rows = (
            await s.scalars(select(UsageRecord).where(UsageRecord.request_id == request_id))
        ).all()
        assert len(rows) == 1
        u = rows[0]
        assert u.usage_source == "provider"
        assert u.total_tokens == u.input_tokens + u.output_tokens
        assert u.pricing_id is not None
        assert u.attempt_id is not None
        price = await s.get(ModelPricing, u.pricing_id)
        assert price is not None
        expected = (
            u.input_tokens * price.input_per_mtok + u.output_tokens * price.output_per_mtok
        ) / Decimal(1_000_000)
        assert u.cost_usd == expected.quantize(Decimal("1e-10"))
        req = await s.get(RequestLog, request_id)
        assert req is not None
        assert req.cost_usd == u.cost_usd
        assert Decimal(resp.json()["modelmesh"]["cost_usd"]) == expected


async def test_billed_failed_attempts_are_counted(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    async with app.state.db.sessionmaker() as s:
        mock = await s.scalar(select(Provider).where(Provider.slug == "mock"))
        assert mock is not None
        hang = LLMModel(
            provider_id=mock.id,
            name="hang",
            provider_model_id="echo+timeout",  # sleeps for the read timeout, then times out
            capabilities=["chat", "streaming"],
            context_window=32768,
            max_output_tokens=4096,
            default_max_output_tokens=256,
        )
        s.add(hang)
        await s.flush()
        s.add(
            ModelPricing(
                model_id=hang.id,
                version=1,
                input_per_mtok=Decimal("1"),
                output_per_mtok=Decimal("2"),
                cached_input_per_mtok=Decimal("1"),
                cache_write_per_mtok=Decimal("1"),
                effective_from=utcnow() - timedelta(minutes=1),
            )
        )
        await s.commit()
    app.state.gateway.invalidate_caches()
    await create_policy(
        client,
        tenant,
        name="flaky-then-echo",
        strategy="priority",
        candidates=[
            {"model": "mock/hang", "priority": 10, "timeout_s": 0.05},
            {"model": "mock/echo", "priority": 1},
        ],
    )
    resp = await chat(client, headers, model="flaky-then-echo")
    assert resp.status_code == 200, resp.text
    request_id = uuid.UUID(resp.json()["modelmesh"]["request_id"])
    async with app.state.db.sessionmaker() as s:
        rows = (
            await s.scalars(
                select(UsageRecord)
                .where(UsageRecord.request_id == request_id)
                .order_by(UsageRecord.id)
            )
        ).all()
        sources = sorted(r.usage_source for r in rows)
        # Each timed-out attempt on mock/slow may have been billed: estimated input-only rows.
        assert sources.count("provider") == 1
        assert sources.count("estimated") >= 1
        assert all(r.output_tokens == 0 for r in rows if r.usage_source == "estimated")
        req = await s.get(RequestLog, request_id)
        assert req is not None
        assert req.cost_usd == sum((r.cost_usd for r in rows if r.cost_usd), Decimal(0))


async def test_v1_usage_groups_and_scope(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    for model in ("mock/echo", "mock/echo", "mock/lorem"):
        assert (await chat(client, headers, model=model)).status_code == 200
    assert (await chat(client, headers, model="mock/down")).status_code >= 500
    by_model = await client.get("/v1/usage?group_by=model", headers=headers)
    assert by_model.status_code == 200, by_model.text
    data = {row.get("label"): row for row in by_model.json()["data"]}
    assert data["mock/echo"]["requests"] == 2
    assert data["mock/lorem"]["requests"] == 1
    assert by_model.json()["currency"] == "USD"
    by_day = (await client.get("/v1/usage", headers=headers)).json()
    assert sum(r["requests"] for r in by_day["data"]) == 4
    assert sum(r["success"] for r in by_day["data"]) == 3
    assert sum(r["errors"] for r in by_day["data"]) == 1

    limited = await create_api_key(client, tenant, scopes=["chat"])
    denied = await client.get("/v1/usage", headers={"Authorization": f"Bearer {limited['key']}"})
    assert denied.status_code == 403
    bad = await client.get(
        "/v1/usage?from=2026-01-01T00:00:00Z&to=2025-01-01T00:00:00Z", headers=headers
    )
    assert bad.status_code == 400


async def test_admin_analytics_match_persisted_rows(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    for _ in range(3):
        assert (await chat(client, headers, model="mock/echo")).status_code == 200
    assert (await chat(client, headers, model="mock/down")).status_code >= 500
    base = f"/admin/v1/orgs/{tenant.org_id}"
    h = tenant.owner.headers
    overview = (await client.get(f"{base}/analytics/overview", headers=h)).json()
    assert overview["requests"] == 4
    assert overview["success"] == 3
    assert overview["errors"] == 1
    assert overview["cache_hit_rate"] is None  # no cache lookups recorded yet: not a fake 0
    assert overview["p95_latency_ms"] is not None
    assert overview["model_distribution"][0]["model"] == "mock/echo"
    avail = {p["provider"]: p for p in overview["provider_availability"]}
    assert avail["mock"]["successful"] == 3
    assert avail["mock"]["attempts"] > 3  # mock/down attempts failed

    async with app.state.db.sessionmaker() as s:
        total = sum((r.cost_usd or Decimal(0)) for r in (await s.scalars(select(RequestLog))).all())
    assert Decimal(overview["cost_usd"]) == total

    cost = (await client.get(f"{base}/analytics/cost?group_by=provider", headers=h)).json()
    mock_row = next(r for r in cost["data"] if r["bucket"] == "mock")
    assert Decimal(mock_row["cost_per_success_usd"]) == Decimal(mock_row["cost_usd"]) / 3
    latency = (await client.get(f"{base}/analytics/latency", headers=h)).json()
    assert latency["data"][0]["model"] == "mock/echo"
    assert latency["data"][0]["requests"] == 3
    by_project = (await client.get(f"{base}/analytics/usage?group_by=project", headers=h)).json()
    assert by_project["data"][0]["bucket"] == tenant.project_id


async def test_request_log_browsing_and_isolation(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client, "acme")
    other, _ = await setup(app, client, "globex")
    ids = []
    for _ in range(3):
        resp = await chat(client, headers, model="mock/echo")
        ids.append(resp.json()["modelmesh"]["request_id"])
    base = f"/admin/v1/orgs/{tenant.org_id}"
    page = (await client.get(f"{base}/requests?limit=2", headers=tenant.owner.headers)).json()
    assert [r["id"] for r in page["data"]] == ids[::-1][:2]
    nxt = await client.get(
        f"{base}/requests?limit=2&cursor={page['next_cursor']}", headers=tenant.owner.headers
    )
    assert [r["id"] for r in nxt.json()["data"]] == [ids[0]]
    detail = (await client.get(f"{base}/requests/{ids[0]}", headers=tenant.owner.headers)).json()
    assert detail["attempts"][0]["outcome"] == "success"
    assert len(detail["usage"]) == 1
    assert "messages" not in detail  # prompt content is never stored in the request log
    # Another tenant sees nothing: neither through its own org nor this one.
    assert (await client.get(f"{base}/requests", headers=other.owner.headers)).status_code == 404
    theirs = await client.get(
        f"/admin/v1/orgs/{other.org_id}/requests/{ids[0]}", headers=other.owner.headers
    )
    assert theirs.status_code == 404
    other_overview = await client.get(
        f"/admin/v1/orgs/{other.org_id}/analytics/overview", headers=other.owner.headers
    )
    assert other_overview.json()["requests"] == 0


async def test_pricing_recalculation(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    for _ in range(2):
        assert (await chat(client, headers, model="mock/echo")).status_code == 200
    admin = await signup_and_login(app, client, "root@example.com", platform_admin=True)
    async with app.state.db.sessionmaker() as s:
        echo = await s.scalar(select(LLMModel).where(LLMModel.name == "echo"))
        assert echo is not None
        old_total = sum(
            (u.cost_usd or Decimal(0)) for u in (await s.scalars(select(UsageRecord))).all()
        )
    # A corrected price (double the original) published as a new version.
    new_price = await client.post(
        f"/admin/v1/models/{echo.id}/pricing",
        json={"input_per_mtok": "0.20", "output_per_mtok": "0.80", "source_url": None},
        headers=admin.headers,
    )
    assert new_price.status_code == 201, new_price.text
    body = {
        "model_id": str(echo.id),
        "pricing_id": new_price.json()["id"],
        "from": (utcnow() - timedelta(hours=1)).isoformat(),
        "to": (utcnow() + timedelta(minutes=1)).isoformat(),
    }
    denied = await client.post(
        "/admin/v1/pricing/recalculate", json=body, headers=tenant.owner.headers
    )
    assert denied.status_code == 403
    resp = await client.post("/admin/v1/pricing/recalculate", json=body, headers=admin.headers)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["usage_rows"] == 2
    assert Decimal(result["old_total_usd"]) == old_total
    assert Decimal(result["new_total_usd"]) == old_total * 2
    async with app.state.db.sessionmaker() as s:
        rows = (await s.scalars(select(UsageRecord))).all()
        assert all(r.original_cost_usd is not None and r.recalculated_at for r in rows)
        assert sum((r.original_cost_usd or Decimal(0)) for r in rows) == old_total
        reqs = (await s.scalars(select(RequestLog))).all()
        assert sum((r.cost_usd or Decimal(0)) for r in reqs) == old_total * 2
        audit = await s.scalar(select(AuditLog).where(AuditLog.action == "pricing.recalculated"))
        assert audit is not None
    # Recalculating again keeps the first original cost.
    again = await client.post("/admin/v1/pricing/recalculate", json=body, headers=admin.headers)
    assert Decimal(again.json()["delta_usd"]) == 0
    async with app.state.db.sessionmaker() as s:
        rows = (await s.scalars(select(UsageRecord))).all()
        assert sum((r.original_cost_usd or Decimal(0)) for r in rows) == old_total
