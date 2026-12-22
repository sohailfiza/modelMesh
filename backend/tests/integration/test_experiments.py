"""Experiments end to end: assignment on live gateway traffic, reproducibility, lifecycle,
results, feedback, prompt-version variants, expiry and isolation."""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update

from app.core.time import utcnow
from app.database.models import Experiment, ExperimentAssignment, RequestFeedback, RequestLog
from tests.conftest import Tenant, create_api_key, create_tenant, signup_and_login
from tests.integration.test_evaluation import base, worker
from tests.integration.test_projects_and_keys import add_member
from tests.integration.test_prompts import add_version, make_prompt

pytestmark = pytest.mark.usefixtures("catalog")
MESSAGES = [{"role": "user", "content": "hello"}]


def experiments(t: Tenant) -> str:
    return f"{base(t)}/experiments"


async def key_headers(client: httpx.AsyncClient, t: Tenant) -> dict[str, str]:
    key = await create_api_key(client, t)
    return {"Authorization": f"Bearer {key['key']}"}


async def create_experiment(
    client: httpx.AsyncClient, t: Tenant, *, start: bool = True, **overrides: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "echo vs lorem",
        "hypothesis": "lorem is no worse",
        "assignment_unit": "request",
        "match": {"model": "mock/echo"},
        "variants": [
            {"name": "control", "weight": 5000},
            {"name": "lorem", "weight": 5000, "model": "mock/lorem"},
        ],
        "primary_metric": "error_rate",
        "min_samples_per_variant": 10,
        **overrides,
    }
    resp = await client.post(experiments(t), json=body, headers=t.owner.headers)
    assert resp.status_code == 201, resp.text
    exp: dict[str, Any] = resp.json()
    if start:
        resp = await client.post(f"{experiments(t)}/{exp['id']}/start", headers=t.owner.headers)
        assert resp.status_code == 200, resp.text
        exp = resp.json()
    return exp


async def chat(client: httpx.AsyncClient, headers: dict[str, str], **body: Any) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions", json={"messages": MESSAGES, **body}, headers=headers
    )


async def test_requests_are_assigned_and_recorded(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    headers = await key_headers(client, t)
    exp = await create_experiment(client, t)
    assert exp["status"] == "running"
    assert [v["name"] for v in exp["variants"]] == ["control", "lorem"]

    seen: Counter[str] = Counter()
    for _ in range(40):
        resp = await chat(client, headers, model="mock/echo", temperature=0)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        variant = body["modelmesh"]["experiment"]["variant"]
        assert resp.headers["X-ModelMesh-Experiment"] == f"{exp['id']}; variant={variant}"
        # The variant decides the model; enrolled traffic never reads the cache.
        assert body["model"] == ("mock/echo" if variant == "control" else "mock/lorem")
        assert "X-ModelMesh-Cache" not in resp.headers
        seen[variant] += 1
    assert set(seen) == {"control", "lorem"}

    # Requests outside the experiment's match are not enrolled.
    other = await chat(client, headers, model="mock/lorem")
    assert "experiment" not in other.json()["modelmesh"]

    async with app.state.db.sessionmaker() as s:
        rows = (
            await s.execute(
                select(ExperimentAssignment, RequestLog.requested_model)
                .join(RequestLog, RequestLog.id == ExperimentAssignment.request_id)
                .where(ExperimentAssignment.experiment_id == uuid.UUID(exp["id"]))
            )
        ).all()
    assert len(rows) == 40
    # requested_model keeps what the client asked for; the routed model is in the decision.
    assert {m for _, m in rows} == {"mock/echo"}
    assert all(0 <= a.bucket < 10_000 for a, _ in rows)

    results = (
        await client.get(f"{experiments(t)}/{exp['id']}/results", headers=t.owner.headers)
    ).json()
    assert results["final"] is False
    by_name = {v["name"]: v for v in results["result"]["variants"]}
    assert by_name["control"]["n"] == seen["control"]
    assert by_name["lorem"]["n"] == seen["lorem"]
    assert "interim_result" in {lim["code"] for lim in results["result"]["limitations"]}


async def test_end_user_assignment_is_sticky(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    headers = await key_headers(client, t)
    await create_experiment(client, t, assignment_unit="end_user")
    variants: dict[str, set[str]] = {}
    for user in ("u1", "u2", "u3", "u4", "u5", "u6"):
        for _ in range(3):
            resp = await chat(client, headers, model="mock/echo", user=user)
            variants.setdefault(user, set()).add(resp.json()["modelmesh"]["experiment"]["variant"])
    assert all(len(v) == 1 for v in variants.values())
    # Without an end-user id the request cannot be enrolled consistently, so it is not.
    resp = await chat(client, headers, model="mock/echo")
    assert "experiment" not in resp.json()["modelmesh"]


async def test_lifecycle_and_conflicts(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    h = t.owner.headers
    headers = await key_headers(client, t)
    exp = await create_experiment(client, t)
    path = f"{experiments(t)}/{exp['id']}"

    # One running experiment per traffic slice.
    clash = await create_experiment(client, t, name="second", start=False)
    resp = await client.post(f"{experiments(t)}/{clash['id']}/start", headers=h)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "experiment_conflict"

    resp = await client.patch(path, json={"name": "renamed"}, headers=h)
    assert resp.status_code == 409  # running experiments are not edited
    assert (await client.post(f"{path}/pause", headers=h)).status_code == 200
    resp = await client.patch(
        path,
        json={"variants": [{"name": "a", "weight": 5000}, {"name": "b", "weight": 5000}]},
        headers=h,
    )
    assert resp.status_code == 409  # variants are fixed after the first start
    resp = await client.patch(
        path, json={"name": "renamed", "min_samples_per_variant": 5}, headers=h
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "renamed"

    # Paused experiments assign nothing.
    resp = await chat(client, headers, model="mock/echo")
    assert "experiment" not in resp.json()["modelmesh"]

    assert (await client.post(f"{path}/start", headers=h)).status_code == 200
    for _ in range(12):
        await chat(client, headers, model="mock/echo")
    resp = await client.post(f"{path}/complete", headers=h)
    assert resp.status_code == 200
    assert resp.json()["status"] == "completed"
    assert (await client.post(f"{path}/start", headers=h)).status_code == 409
    results = (await client.get(f"{path}/results", headers=h)).json()
    assert results["final"] is True
    assert sum(v["n"] for v in results["result"]["variants"]) == 12
    # The completed experiment frees the slice for the other one.
    assert (
        await client.post(f"{experiments(t)}/{clash['id']}/start", headers=h)
    ).status_code == 200

    async with app.state.db.sessionmaker() as s:
        status = await s.scalar(
            select(Experiment.status).where(Experiment.id == uuid.UUID(exp["id"]))
        )
    assert status == "completed"


async def test_failing_variant_loses_on_error_rate(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    headers = await key_headers(client, t)
    admin = await signup_and_login(app, client, "root@platform.example.com", platform_admin=True)
    resp = await client.post(
        "/admin/v1/models",
        json={
            "provider": "mock",
            "name": "rejects",
            "provider_model_id": "echo+error-400",
            "context_window": 8000,
            "max_output_tokens": 1000,
        },
        headers=admin.headers,
    )
    assert resp.status_code == 201, resp.text
    exp = await create_experiment(
        client,
        t,
        variants=[
            {"name": "control", "weight": 5000},
            {"name": "broken", "weight": 5000, "model": "mock/rejects"},
        ],
    )
    statuses: Counter[int] = Counter()
    for _ in range(60):
        statuses[(await chat(client, headers, model="mock/echo")).status_code] += 1
    assert statuses[200] > 10
    assert statuses[400] > 10
    resp = await client.post(f"{experiments(t)}/{exp['id']}/complete", headers=t.owner.headers)
    assert resp.status_code == 200
    result = (
        await client.get(f"{experiments(t)}/{exp['id']}/results", headers=t.owner.headers)
    ).json()["result"]
    assert result["status"] == "winner"
    assert result["winner"] == "control"
    broken = next(v for v in result["variants"] if v["name"] == "broken")
    assert broken["error_rate"] == 1.0


async def test_feedback(app: FastAPI, client: httpx.AsyncClient) -> None:
    acme = await create_tenant(app, client, "acme")
    globex = await create_tenant(app, client, "globex")
    headers = await key_headers(client, acme)
    exp = await create_experiment(client, acme)
    resp = await chat(client, headers, model="mock/echo")
    rid = resp.json()["modelmesh"]["request_id"]

    resp = await client.post(
        "/v1/feedback", json={"request_id": rid, "score": 0.25, "label": "meh"}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    resp = await client.post(
        "/v1/feedback",
        json={"request_id": rid, "score": 0.9, "comment": "better on reflection"},
        headers=headers,
    )
    assert resp.status_code == 200
    async with app.state.db.sessionmaker() as s:
        rows = (await s.scalars(select(RequestFeedback))).all()
    assert len(rows) == 1
    assert float(rows[0].score or 0) == 0.9
    assert rows[0].label is None  # the later submission replaces the earlier one

    resp = await client.post("/v1/feedback", json={"request_id": rid}, headers=headers)
    assert resp.status_code == 422
    other = await key_headers(client, globex)
    resp = await client.post("/v1/feedback", json={"request_id": rid, "score": 1}, headers=other)
    assert resp.status_code == 404
    resp = await client.post(
        "/v1/feedback", json={"request_id": str(uuid.uuid4()), "score": 1}, headers=headers
    )
    assert resp.status_code == 404

    results = (
        await client.get(f"{experiments(acme)}/{exp['id']}/results", headers=acme.owner.headers)
    ).json()["result"]
    assert sum(v["feedback_score"]["n"] for v in results["variants"]) == 1


async def test_prompt_version_variants(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    headers = await key_headers(client, t)
    pid, _ = await make_prompt(client, t)
    draft = await add_version(client, t, pid, "Brief weather for {{city}}")

    body = {
        "match": {"prompt": "weather"},
        "variants": [
            {"name": "v1", "weight": 5000, "prompt_version": 1},
            {"name": "v2", "weight": 5000, "prompt_version": draft["version"]},
        ],
    }
    exp = await create_experiment(client, t, start=False, **body)
    # Live traffic only uses published versions.
    resp = await client.post(f"{experiments(t)}/{exp['id']}/start", headers=t.owner.headers)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "prompt_version_not_published"
    await client.post(f"{base(t)}/prompts/{pid}/versions/2/publish", headers=t.owner.headers)
    resp = await client.post(f"{experiments(t)}/{exp['id']}/start", headers=t.owner.headers)
    assert resp.status_code == 200, resp.text

    contents: dict[str, set[str]] = {}
    for _ in range(30):
        resp = await client.post(
            "/v1/chat/completions",
            json={"modelmesh": {"prompt": {"name": "weather", "variables": {"city": "Oslo"}}}},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        mm = resp.json()["modelmesh"]
        assert mm["prompt"]["version"] == int(mm["experiment"]["variant"][1])
        contents.setdefault(mm["experiment"]["variant"], set()).add(
            resp.json()["choices"][0]["message"]["content"]
        )
    assert contents == {
        "v1": {"Echo: Weather in Oslo, short"},
        "v2": {"Echo: Brief weather for Oslo"},
    }


async def test_expired_experiments_are_completed_by_the_worker(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    t = await create_tenant(app, client, "acme")
    exp = await create_experiment(client, t, ends_at=(utcnow() + timedelta(hours=1)).isoformat())
    async with app.state.db.sessionmaker() as s:
        await s.execute(
            update(Experiment)
            .where(Experiment.id == uuid.UUID(exp["id"]))
            .values(ends_at=utcnow() - timedelta(seconds=1))
        )
        await s.commit()
    from app.workers.queue import JobQueue

    async with app.state.db.sessionmaker() as s:
        await JobQueue.enqueue(s, "experiments.complete_expired", {})
        await s.commit()
    assert await worker(app).run_once() is not None
    got = (await client.get(f"{experiments(t)}/{exp['id']}", headers=t.owner.headers)).json()
    assert got["status"] == "completed"
    results = (
        await client.get(f"{experiments(t)}/{exp['id']}/results", headers=t.owner.headers)
    ).json()
    assert results["final"] is True
    assert results["result"]["status"] == "insufficient_data"


async def test_experiments_are_isolated_and_need_developer(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    acme = await create_tenant(app, client, "acme")
    globex = await create_tenant(app, client, "globex")
    exp = await create_experiment(client, acme)
    for path in (f"{experiments(acme)}/{exp['id']}", f"{experiments(acme)}/{exp['id']}/results"):
        assert (await client.get(path, headers=globex.owner.headers)).status_code in (403, 404)
    # Another tenant's traffic for the same model is never enrolled in acme's experiment.
    headers = await key_headers(client, globex)
    resp = await chat(client, headers, model="mock/echo")
    assert "experiment" not in resp.json()["modelmesh"]

    viewer = await signup_and_login(app, client, "viewer@acme.example.com")
    await add_member(client, acme, "viewer@acme.example.com", "viewer")
    resp = await client.post(f"{experiments(acme)}/{exp['id']}/pause", headers=viewer.headers)
    assert resp.status_code == 403
    assert (
        await client.get(f"{experiments(acme)}/{exp['id']}/results", headers=viewer.headers)
    ).status_code == 200

    # Variant models are validated against routing when the experiment is created.
    resp = await client.post(
        experiments(acme),
        json={
            "name": "bad model",
            "match": {"model": "mock/lorem"},
            "variants": [
                {"name": "a", "weight": 5000},
                {"name": "b", "weight": 5000, "model": "mock/does-not-exist"},
            ],
        },
        headers=acme.owner.headers,
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["param"] == "variants[1].model"
    async with app.state.db.sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(ExperimentAssignment)) == 0


async def test_listing_and_editing_drafts(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    h = t.owner.headers
    exp = await create_experiment(client, t, start=False)
    resp = await client.patch(
        f"{experiments(t)}/{exp['id']}",
        json={
            "variants": [
                {"name": "control", "weight": 2000},
                {"name": "json", "weight": 8000, "model": "mock/json"},
            ],
            "ends_at": (utcnow() + timedelta(days=7)).isoformat(),
        },
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    assert [(v["name"], v["weight"]) for v in resp.json()["variants"]] == [
        ("control", 2000),
        ("json", 8000),
    ]
    resp = await client.patch(
        f"{experiments(t)}/{exp['id']}",
        json={"starts_at": (utcnow() + timedelta(days=8)).isoformat()},
        headers=h,
    )
    assert resp.status_code == 400  # would end before it starts
    listed = (await client.get(experiments(t), headers=h)).json()
    assert [e["name"] for e in listed] == ["echo vs lorem"]
    resp = await client.post(
        experiments(t),
        json={
            "name": "echo vs lorem",
            "match": {"model": "x"},
            "variants": [{"name": "a", "weight": 5000}, {"name": "b", "weight": 5000}],
        },
        headers=h,
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "experiment_name_taken"
