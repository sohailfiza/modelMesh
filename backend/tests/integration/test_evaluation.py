"""Evaluation engine end to end: datasets, runs executed by the worker, reports, isolation."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.database.models import (
    EvaluationResult,
    EvaluationRun,
    Job,
    RequestLog,
    UsageRecord,
)
from app.evaluation.executor import EvaluationExecutor
from app.workers.queue import JobQueue
from app.workers.runtime import build_handlers
from app.workers.worker import Worker
from tests.conftest import Tenant, create_tenant, signup_and_login
from tests.integration.test_projects_and_keys import add_member

pytestmark = pytest.mark.usefixtures("catalog")


def base(t: Tenant) -> str:
    return f"/admin/v1/orgs/{t.org_id}/projects/{t.project_id}"


def arithmetic_cases(n: int) -> list[dict[str, Any]]:
    # mock/echo answers "Echo: <prompt>", so exact_match against that reference passes for echo
    # and fails for lorem; the mock judge scores 5 when the answer contains the reference.
    return [
        {
            "input": {"prompt": f"What is {i} + {i}?"},
            "reference": f"Echo: What is {i} + {i}?",
            "external_id": f"case-{i}",
        }
        for i in range(n)
    ]


async def make_dataset(
    client: httpx.AsyncClient, t: Tenant, cases: list[dict[str, Any]], name: str = "arith"
) -> str:
    resp = await client.post(
        f"{base(t)}/datasets", json={"name": name, "task_type": "qa"}, headers=t.owner.headers
    )
    assert resp.status_code == 201, resp.text
    ds = resp.json()["id"]
    resp = await client.post(
        f"{base(t)}/datasets/{ds}/versions", json={"cases": cases}, headers=t.owner.headers
    )
    assert resp.status_code == 201, resp.text
    return str(ds)


async def create_run(
    client: httpx.AsyncClient, t: Tenant, dataset_id: str, **overrides: Any
) -> httpx.Response:
    body: dict[str, Any] = {
        "name": "echo vs lorem",
        "dataset_id": dataset_id,
        "targets": [
            {"label": "echo", "model": "mock/echo", "params": {"temperature": 0}},
            {"label": "lorem", "model": "mock/lorem", "params": {"max_tokens": 5}},
        ],
        "metrics": [{"name": "exact_match"}, {"name": "contains"}],
        **overrides,
    }
    return await client.post(f"{base(t)}/eval-runs", json=body, headers=t.owner.headers)


def worker(app: FastAPI) -> Worker:
    return Worker(
        JobQueue(app.state.db.sessionmaker, base_backoff_s=0),
        build_handlers(app.state.db, app.state.gateway),
        worker_id="test-worker",
    )


async def run_to_end(
    app: FastAPI, client: httpx.AsyncClient, t: Tenant, run_id: str
) -> dict[str, Any]:
    while await worker(app).run_once() is not None:
        pass
    resp = await client.get(f"{base(t)}/eval-runs/{run_id}", headers=t.owner.headers)
    assert resp.status_code == 200
    data: dict[str, Any] = resp.json()
    return data


# --- datasets ----------------------------------------------------------------------------


async def test_dataset_versions_are_immutable(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(3))
    h = t.owner.headers
    again = await client.post(
        f"{base(t)}/datasets/{ds}/versions", json={"cases": arithmetic_cases(3)}, headers=h
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "dataset_version_unchanged"
    v2 = await client.post(
        f"{base(t)}/datasets/{ds}/versions",
        json={"cases": arithmetic_cases(5), "notes": "more"},
        headers=h,
    )
    assert v2.status_code == 201
    assert v2.json()["version"] == 2
    assert v2.json()["case_count"] == 5

    detail = (await client.get(f"{base(t)}/datasets/{ds}", headers=h)).json()
    assert [v["version"] for v in detail["versions"]] == [2, 1]
    assert detail["latest_version"] == 2
    listed = (await client.get(f"{base(t)}/datasets", headers=h)).json()
    assert listed[0]["latest_version"] == 2

    page = (await client.get(f"{base(t)}/datasets/{ds}/versions/2/cases?limit=2", headers=h)).json()
    assert [c["ordinal"] for c in page["data"]] == [0, 1]
    rest = (
        await client.get(
            f"{base(t)}/datasets/{ds}/versions/2/cases?limit=10&cursor={page['next_cursor']}",
            headers=h,
        )
    ).json()
    assert [c["ordinal"] for c in rest["data"]] == [2, 3, 4]
    assert rest["data"][0]["external_id"] == "case-2"

    dup = await client.post(f"{base(t)}/datasets", json={"name": "arith"}, headers=h)
    assert dup.status_code == 409

    async with app.state.db.sessionmaker() as s:  # enforced by a trigger, not just the API
        with pytest.raises(DBAPIError, match="immutable"):
            await s.execute(text("UPDATE evaluation_cases SET reference = '\"x\"'"))
        await s.rollback()


async def test_case_validation(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    resp = await client.post(f"{base(t)}/datasets", json={"name": "d"}, headers=t.owner.headers)
    ds = resp.json()["id"]
    bad = await client.post(
        f"{base(t)}/datasets/{ds}/versions",
        json={"cases": [{"input": {"text": "x"}}]},
        headers=t.owner.headers,
    )
    assert bad.status_code == 422


# --- runs ----------------------------------------------------------------------------------


async def test_run_end_to_end(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(4))
    resp = await create_run(
        client,
        t,
        ds,
        metrics=[
            {"name": "exact_match"},
            {"name": "contains"},
            {
                "name": "llm_judge",
                "config": {
                    "model": "mock/judge",
                    "criteria": "Does the answer match the reference?",
                },
            },
        ],
        repetitions=2,
    )
    assert resp.status_code == 201, resp.text
    run = resp.json()
    assert run["status"] == "queued"
    assert run["total_pairs"] == 4 * 2 * 2
    assert [x["label"] for x in run["targets"]] == ["echo", "lorem"]

    final = await run_to_end(app, client, t, run["id"])
    assert final["status"] == "completed", final
    assert final["completed_pairs"] == 16
    assert Decimal(final["cost_usd"]) > 0

    report = (
        await client.get(f"{base(t)}/eval-runs/{run['id']}/report", headers=t.owner.headers)
    ).json()
    by_label = {x["label"]: x for x in report["targets"]}
    echo, lorem = by_label["echo"], by_label["lorem"]
    assert echo["results"] == 8
    assert echo["errors"] == 0
    assert echo["metrics"]["exact_match"]["pass_rate"] == 1.0
    assert lorem["metrics"]["exact_match"]["pass_rate"] == 0.0
    assert echo["metrics"]["llm_judge"]["mean"] == 5.0
    assert lorem["metrics"]["llm_judge"]["mean"] == 1.0
    assert echo["metrics"]["llm_judge"]["model_graded"] is True
    assert Decimal(echo["judge_cost_usd"]) > 0
    exact = next(c for c in report["comparisons"] if c["metric"] == "exact_match")
    assert exact["n_paired"] == 8
    assert exact["only_a_passed"] == 8
    assert exact["verdict"] == "insufficient_data"  # 8 pairs < 30
    lim = report["limitations"]
    assert "low_sample" in lim
    assert lim["self_preference_risk"] == ["echo", "lorem"]  # judge and targets are both mock
    assert "model_graded" in lim

    results = (
        await client.get(
            f"{base(t)}/eval-runs/{run['id']}/results?limit=100", headers=t.owner.headers
        )
    ).json()["data"]
    assert len(results) == 16
    one = next(r for r in results if r["output"]["model"] == "mock/echo")
    assert one["scores"]["exact_match"]["passed"] is True
    assert one["judge"]["prompt_version"] == "judge-v1"
    assert len(one["judge"]["rubric_hash"]) == 64

    async with app.state.db.sessionmaker() as s:
        sources = (
            await s.scalars(
                select(RequestLog.source).where(RequestLog.organization_id == uuid.UUID(t.org_id))
            )
        ).all()
        usage_sources = set(
            (
                await s.scalars(
                    select(UsageRecord.source).where(
                        UsageRecord.organization_id == uuid.UUID(t.org_id)
                    )
                )
            ).all()
        )
        cache = (
            await s.scalars(
                select(RequestLog.cache_result).where(
                    RequestLog.organization_id == uuid.UUID(t.org_id)
                )
            )
        ).all()
        job_status = await s.scalar(select(Job.status).where(Job.kind == "evaluation.run"))
    assert len(sources) == 32  # 16 target calls + 16 judge calls
    assert set(sources) == {"evaluation"}
    assert usage_sources == {"evaluation"}
    assert set(cache) == {None}  # evaluation never uses the response cache
    assert job_status == "succeeded"


async def test_statistically_supported_verdict(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(35))
    run = (await create_run(client, t, ds, metrics=[{"name": "exact_match"}], concurrency=8)).json()
    final = await run_to_end(app, client, t, run["id"])
    assert final["status"] == "completed"
    report = (
        await client.get(f"{base(t)}/eval-runs/{run['id']}/report", headers=t.owner.headers)
    ).json()
    cmp = report["comparisons"][0]
    assert cmp["n_paired"] == 35
    assert cmp["p_value"] < 1e-9
    assert cmp["verdict"] == "a_better"
    assert "low_sample" not in report["limitations"]


async def test_run_validation_errors(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(2))

    async def err(**kw: Any) -> dict[str, Any]:
        resp = await create_run(client, t, ds, **kw)
        assert resp.status_code in (400, 404, 422), resp.text
        data: dict[str, Any] = resp.json()["error"]
        return data

    e = await err(targets=[{"label": "x", "model": "nope/missing"}])
    assert e["param"] == "targets[0]"
    e = await err(metrics=[{"name": "bleu"}])
    assert "unknown metric" in e["message"]
    e = await err(metrics=[{"name": "regex_match", "config": {"pattern": "("}}])
    assert e["param"] == "metrics[0]"
    e = await err(metrics=[{"name": "llm_judge", "config": {"model": "nope/x", "criteria": "c"}}])
    assert e["param"] == "metrics[0].config.model"
    e = await err(dataset_version=9)
    assert e["code"] == "resource_not_found"
    async with app.state.db.sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(EvaluationRun)) == 0
        assert await s.scalar(select(func.count()).select_from(Job)) == 0


async def test_resume_after_a_crash(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(5))
    run = (await create_run(client, t, ds, concurrency=1)).json()

    original = EvaluationExecutor._run_pair
    calls = {"n": 0}

    async def crash_after_three(self: EvaluationExecutor, *args: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] > 3:
            raise RuntimeError("worker crashed")
        return await original(self, *args, **kw)

    monkeypatch.setattr(EvaluationExecutor, "_run_pair", crash_after_three)
    await worker(app).run_once()
    async with app.state.db.sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(EvaluationResult)) == 3
        assert await s.scalar(select(Job.status)) == "retry"
        assert await s.scalar(select(EvaluationRun.status)) == "running"

    monkeypatch.setattr(EvaluationExecutor, "_run_pair", original)
    final = await run_to_end(app, client, t, run["id"])
    assert final["status"] == "completed"
    assert final["completed_pairs"] == 10
    async with app.state.db.sessionmaker() as s:
        pairs = (
            await s.execute(
                select(
                    EvaluationResult.target_id,
                    EvaluationResult.case_id,
                    EvaluationResult.repetition,
                )
            )
        ).all()
    assert len(pairs) == len(set(pairs)) == 10  # every pair exactly once


async def test_cancel_queued_and_running(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(3))
    queued = (await create_run(client, t, ds)).json()
    resp = await client.post(f"{base(t)}/eval-runs/{queued['id']}/cancel", headers=t.owner.headers)
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"
    again = await client.post(f"{base(t)}/eval-runs/{queued['id']}/cancel", headers=t.owner.headers)
    assert again.status_code == 409
    async with app.state.db.sessionmaker() as s:
        assert await s.scalar(select(Job.status)) == "cancelled"

    running = (await create_run(client, t, ds)).json()
    async with app.state.db.sessionmaker() as s:  # the worker has claimed it
        await s.execute(
            update(EvaluationRun)
            .where(EvaluationRun.id == uuid.UUID(running["id"]))
            .values(status="running")
        )
        await s.commit()
    resp = await client.post(f"{base(t)}/eval-runs/{running['id']}/cancel", headers=t.owner.headers)
    assert resp.json()["cancel_requested"] is True
    final = await run_to_end(app, client, t, running["id"])
    assert final["status"] == "cancelled"
    assert final["error"]["code"] == "cancelled"
    assert final["completed_pairs"] == 0


async def test_cost_cap_stops_the_run(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(10))
    run = (await create_run(client, t, ds, concurrency=1, max_cost_usd="0.000001")).json()
    final = await run_to_end(app, client, t, run["id"])
    assert final["status"] == "cancelled"
    assert final["error"]["code"] == "cost_cap_reached"
    assert 1 <= final["completed_pairs"] < 20
    assert "incomplete" in final["limitations"]


async def test_hard_budget_stops_the_run(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(10))
    resp = await client.post(
        f"/admin/v1/orgs/{t.org_id}/budgets",
        json={
            "scope_type": "project",
            "scope_id": t.project_id,
            "period": "monthly",
            "limit_usd": "0.0000001",
        },
        headers=t.owner.headers,
    )
    assert resp.status_code == 201, resp.text
    run = (await create_run(client, t, ds, concurrency=1)).json()
    final = await run_to_end(app, client, t, run["id"])
    assert final["status"] == "cancelled"
    assert final["error"]["code"] == "budget_exceeded"
    results = (
        await client.get(
            f"{base(t)}/eval-runs/{run['id']}/results?failed_only=true", headers=t.owner.headers
        )
    ).json()["data"]
    assert results
    assert results[0]["error"]["code"] == "budget_exceeded"


async def test_failing_target_is_reported_not_fatal(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(3))
    run = (
        await create_run(
            client,
            t,
            ds,
            targets=[
                {"label": "echo", "model": "mock/echo"},
                {"label": "down", "model": "mock/down"},
            ],
        )
    ).json()
    final = await run_to_end(app, client, t, run["id"])
    assert final["status"] == "completed"
    report = (
        await client.get(f"{base(t)}/eval-runs/{run['id']}/report", headers=t.owner.headers)
    ).json()
    down = next(x for x in report["targets"] if x["label"] == "down")
    assert down["failure_rate"] == 1.0
    assert down["metrics"]["exact_match"]["n"] == 0
    assert report["comparisons"][0]["n_paired"] == 0


async def test_evaluation_is_tenant_isolated_and_role_checked(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    acme = await create_tenant(app, client, "acme")
    globex = await create_tenant(app, client, "globex")
    ds = await make_dataset(client, acme, arithmetic_cases(2))
    run = (await create_run(client, acme, ds)).json()

    # globex uses its own org path with acme's ids, and acme's path with its own token
    other = f"/admin/v1/orgs/{globex.org_id}/projects/{globex.project_id}"
    for path in (
        f"{other}/datasets/{ds}",
        f"{other}/eval-runs/{run['id']}",
        f"{other}/eval-runs/{run['id']}/report",
        f"{other}/eval-runs/{run['id']}/results",
    ):
        assert (await client.get(path, headers=globex.owner.headers)).status_code == 404, path
    assert (
        await client.get(f"{base(acme)}/eval-runs/{run['id']}", headers=globex.owner.headers)
    ).status_code in (403, 404)
    resp = await create_run(client, globex, ds)  # acme's dataset id in globex's project
    assert resp.status_code == 404

    viewer = await signup_and_login(app, client, "viewer@acme.example.com")
    await add_member(client, acme, "viewer@acme.example.com", "viewer")
    assert (
        await client.get(f"{base(acme)}/eval-runs/{run['id']}", headers=viewer.headers)
    ).status_code == 200
    resp = await client.post(
        f"{base(acme)}/eval-runs",
        headers=viewer.headers,
        json={
            "name": "x",
            "dataset_id": ds,
            "targets": [{"label": "a", "model": "mock/echo"}],
            "metrics": [{"name": "exact_match"}],
        },
    )
    assert resp.status_code == 403
    metrics = (
        await client.get(f"/admin/v1/orgs/{acme.org_id}/metrics", headers=viewer.headers)
    ).json()
    assert {m["name"] for m in metrics} >= {"exact_match", "llm_judge", "semantic_similarity"}


async def test_concurrent_version_creation_never_errors(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Racing writers of the next version number get 201 or 409, never a 500."""
    import asyncio

    t = await create_tenant(app, client, "acme")
    ds = await make_dataset(client, t, arithmetic_cases(2))
    responses = await asyncio.gather(
        *(
            client.post(
                f"{base(t)}/datasets/{ds}/versions",
                json={"cases": arithmetic_cases(3 + i)},
                headers=t.owner.headers,
            )
            for i in range(6)
        )
    )
    statuses = [r.status_code for r in responses]
    assert set(statuses) <= {201, 409}, [r.text for r in responses]
    assert 201 in statuses
    for r in responses:
        if r.status_code == 409:
            assert r.json()["error"]["code"] == "dataset_version_conflict"
    detail = (await client.get(f"{base(t)}/datasets/{ds}", headers=t.owner.headers)).json()
    numbers = [v["version"] for v in detail["versions"]]
    assert len(numbers) == len(set(numbers)) == 1 + statuses.count(201)
