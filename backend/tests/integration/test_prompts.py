"""Prompt management end to end: versions, immutability, labels and rollback, rendering in the
gateway, cache namespacing, prompt tests, evaluation targets and tenant isolation."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.database.models import AuditLog, EvaluationRunTarget, RequestLog
from tests.conftest import Tenant, create_api_key, create_tenant, signup_and_login
from tests.integration.test_evaluation import base, make_dataset, run_to_end
from tests.integration.test_projects_and_keys import add_member

pytestmark = pytest.mark.usefixtures("catalog")

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"city": {"type": "string"}, "style": {"type": "string", "default": "short"}},
    "required": ["city"],
}


def prompts(t: Tenant) -> str:
    return f"{base(t)}/prompts"


async def make_prompt(
    client: httpx.AsyncClient,
    t: Tenant,
    *,
    name: str = "weather",
    content: str = "Weather in {{city}}, {{ style }}",
    publish_label: str | None = "production",
    default_model: str | None = "mock/echo",
) -> tuple[str, dict[str, Any]]:
    h = t.owner.headers
    resp = await client.post(prompts(t), json={"name": name, "tags": ["demo"]}, headers=h)
    assert resp.status_code == 201, resp.text
    pid = resp.json()["id"]
    version = await add_version(client, t, pid, content, default_model=default_model)
    if publish_label is not None:
        resp = await client.post(
            f"{prompts(t)}/{pid}/versions/{version['version']}/publish",
            json={"label": publish_label},
            headers=h,
        )
        assert resp.status_code == 200, resp.text
        version = resp.json()
    return pid, version


async def add_version(
    client: httpx.AsyncClient,
    t: Tenant,
    pid: str,
    content: str,
    *,
    default_model: str | None = "mock/echo",
    publish: bool = False,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "template": [
            {"role": "system", "content": "You are terse."},
            {"role": "user", "content": content},
        ],
        "variables": SCHEMA,
        "default_params": {"temperature": 0},
        "changelog": "initial",
    }
    if default_model:
        body["default_model"] = default_model
    resp = await client.post(f"{prompts(t)}/{pid}/versions", json=body, headers=t.owner.headers)
    assert resp.status_code == 201, resp.text
    version: dict[str, Any] = resp.json()
    if publish:
        resp = await client.post(
            f"{prompts(t)}/{pid}/versions/{version['version']}/publish", headers=t.owner.headers
        )
        assert resp.status_code == 200, resp.text
        version = resp.json()
    return version


async def gateway(app: FastAPI, client: httpx.AsyncClient, t: Tenant) -> dict[str, str]:
    key = await create_api_key(client, t)
    return {"Authorization": f"Bearer {key['key']}"}


async def chat(client: httpx.AsyncClient, headers: dict[str, str], **body: Any) -> httpx.Response:
    return await client.post("/v1/chat/completions", json=body, headers=headers)


# --- lifecycle -----------------------------------------------------------------------------


async def test_version_lifecycle_labels_and_rollback(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    t = await create_tenant(app, client, "acme")
    h = t.owner.headers
    pid, v1 = await make_prompt(client, t, publish_label=None)
    assert v1["status"] == "draft"
    assert v1["version"] == 1

    # Drafts are editable; template errors are rejected.
    resp = await client.patch(
        f"{prompts(t)}/{pid}/versions/1", json={"changelog": "edited"}, headers=h
    )
    assert resp.status_code == 200
    assert resp.json()["changelog"] == "edited"
    resp = await client.patch(
        f"{prompts(t)}/{pid}/versions/1",
        json={"template": [{"role": "user", "content": "{{ unknown }}"}]},
        headers=h,
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_prompt_template"

    # Labels only point at published versions.
    resp = await client.put(f"{prompts(t)}/{pid}/labels/production", json={"version": 1}, headers=h)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "prompt_version_not_published"

    resp = await client.post(
        f"{prompts(t)}/{pid}/versions/1/publish", json={"label": "production"}, headers=h
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "published"
    resp = await client.patch(
        f"{prompts(t)}/{pid}/versions/1", json={"changelog": "too late"}, headers=h
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "prompt_version_immutable"

    await add_version(client, t, pid, "Forecast for {{city}}", publish=True)
    resp = await client.put(f"{prompts(t)}/{pid}/labels/production", json={"version": 2}, headers=h)
    assert resp.status_code == 200
    assert resp.json()["version"] == 2
    # Rollback = move the label back.
    resp = await client.put(f"{prompts(t)}/{pid}/labels/production", json={"version": 1}, headers=h)
    assert resp.status_code == 200

    detail = (await client.get(f"{prompts(t)}/{pid}", headers=h)).json()
    assert detail["latest_version"] == 2
    assert detail["labels"] == {"production": 1}

    # A labelled version cannot be archived; once the label moves, it can.
    resp = await client.post(f"{prompts(t)}/{pid}/versions/1/archive", headers=h)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "prompt_version_labelled"
    await client.put(f"{prompts(t)}/{pid}/labels/production", json={"version": 2}, headers=h)
    resp = await client.post(f"{prompts(t)}/{pid}/versions/1/archive", headers=h)
    assert resp.status_code == 200
    assert resp.json()["status"] == "archived"

    async with app.state.db.sessionmaker() as s:
        moves = (
            await s.scalars(
                select(AuditLog.changes)
                .where(AuditLog.action == "prompt.label_move")
                .order_by(AuditLog.created_at)
            )
        ).all()
    assert [(m["from_version"], m["to_version"]) for m in moves] == [
        (None, 1),
        (1, 2),
        (2, 1),
        (1, 2),
    ]

    resp = await client.post(prompts(t), json={"name": "weather"}, headers=h)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "prompt_name_taken"


async def test_published_versions_are_immutable_in_the_database(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    t = await create_tenant(app, client, "acme")
    _, v1 = await make_prompt(client, t)
    async with app.state.db.sessionmaker() as s:
        with pytest.raises(DBAPIError, match="immutable"):
            await s.execute(
                text("UPDATE prompt_versions SET template = '[]'::jsonb WHERE id = :id"),
                {"id": v1["id"]},
            )
        await s.rollback()
        with pytest.raises(DBAPIError, match="immutable"):
            await s.execute(
                text(
                    "UPDATE prompt_versions SET status = 'draft', published_at = NULL "
                    "WHERE id = :id"
                ),
                {"id": v1["id"]},
            )
        await s.rollback()
        # Archiving (a status change only) is allowed.
        await s.execute(
            text("UPDATE prompt_versions SET status = 'archived' WHERE id = :id"),
            {"id": v1["id"]},
        )
        await s.rollback()


# --- gateway -------------------------------------------------------------------------------


async def test_gateway_renders_prompt(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    headers = await gateway(app, client, t)
    _, v1 = await make_prompt(client, t)

    resp = await chat(
        client, headers, modelmesh={"prompt": {"name": "weather", "variables": {"city": "Oslo"}}}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # No model in the request: the version's default model answered.
    assert body["model"] == "mock/echo"
    assert body["choices"][0]["message"]["content"] == "Echo: Weather in Oslo, short"
    assert body["modelmesh"]["prompt"] == {
        "name": "weather",
        "version": 1,
        "version_id": v1["id"],
    }
    assert resp.headers["X-ModelMesh-Prompt"] == "weather@1"
    async with app.state.db.sessionmaker() as s:
        row = await s.get(RequestLog, uuid.UUID(body["modelmesh"]["request_id"]))
    assert row is not None
    assert str(row.prompt_version_id) == v1["id"]
    assert row.requested_model == "mock/echo"

    # Request messages are appended after the rendered prompt; an explicit model wins.
    resp = await chat(
        client,
        headers,
        model="mock/lorem",
        messages=[{"role": "user", "content": "and tomorrow?"}],
        max_tokens=3,
        modelmesh={"prompt": {"name": "weather", "variables": {"city": "Oslo"}}},
    )
    assert resp.status_code == 200
    assert resp.json()["model"] == "mock/lorem"
    resp = await chat(
        client,
        headers,
        messages=[{"role": "user", "content": "and tomorrow?"}],
        modelmesh={"prompt": {"name": "weather", "variables": {"city": "Oslo"}}},
    )
    assert resp.json()["choices"][0]["message"]["content"] == "Echo: and tomorrow?"


async def test_gateway_prompt_errors(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    headers = await gateway(app, client, t)
    pid, _ = await make_prompt(client, t)
    await add_version(client, t, pid, "Draft {{city}}")  # v2 stays a draft

    cases: list[tuple[dict[str, Any], int, str]] = [
        ({"name": "weather"}, 400, "prompt_render_failed"),  # city is required
        ({"name": "weather", "variables": {"city": "x", "zip": 1}}, 400, "prompt_render_failed"),
        ({"name": "weather", "variables": {"city": 5}}, 400, "prompt_render_failed"),
        ({"name": "nope", "variables": {}}, 404, "prompt_not_found"),
        ({"name": "weather", "label": "staging"}, 404, "prompt_not_found"),
        (
            {"name": "weather", "version": 2, "variables": {"city": "x"}},
            400,
            "prompt_version_not_published",
        ),
    ]
    for ref, status, code in cases:
        resp = await chat(client, headers, modelmesh={"prompt": ref})
        assert resp.status_code == status, (ref, resp.text)
        assert resp.json()["error"]["code"] == code, ref

    # A version without a default model needs an explicit model.
    await make_prompt(client, t, name="bare", default_model=None)
    resp = await chat(
        client, headers, modelmesh={"prompt": {"name": "bare", "variables": {"city": "x"}}}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["param"] == "model"


async def test_label_move_applies_immediately_and_splits_cache(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    t = await create_tenant(app, client, "acme")
    headers = await gateway(app, client, t)
    pid, _ = await make_prompt(client, t)
    # Same template text in v2: only the version differs.
    await add_version(client, t, pid, "Weather in {{city}}, {{ style }}", publish=True)
    ref = {"prompt": {"name": "weather", "variables": {"city": "Oslo"}}}

    first = await chat(client, headers, modelmesh=ref)
    second = await chat(client, headers, modelmesh=ref)
    assert first.headers["X-ModelMesh-Cache"] == "miss"
    assert second.headers["X-ModelMesh-Cache"] == "exact"

    await client.put(
        f"{prompts(t)}/{pid}/labels/production", json={"version": 2}, headers=t.owner.headers
    )
    third = await chat(client, headers, modelmesh=ref)
    assert third.json()["modelmesh"]["prompt"]["version"] == 2
    assert third.headers["X-ModelMesh-Cache"] == "miss"  # new version, new cache namespace


async def test_prompt_test_endpoint(app: FastAPI, client: httpx.AsyncClient) -> None:
    t = await create_tenant(app, client, "acme")
    pid, _ = await make_prompt(client, t)
    draft = await add_version(client, t, pid, "Draft for {{city}}")
    resp = await client.post(
        f"{prompts(t)}/{pid}/versions/{draft['version']}/test",
        json={"variables": {"city": "Rome"}},
        headers=t.owner.headers,
    )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["content"] == "Echo: Draft for Rome"
    assert out["prompt_version_id"] == draft["id"]
    async with app.state.db.sessionmaker() as s:
        row = await s.get(RequestLog, uuid.UUID(out["request_id"]))
    assert row is not None
    assert row.source == "prompt_test"
    assert str(row.prompt_version_id) == draft["id"]

    viewer = await signup_and_login(app, client, "viewer@acme.example.com")
    await add_member(client, t, "viewer@acme.example.com", "viewer")
    resp = await client.post(
        f"{prompts(t)}/{pid}/versions/1/test",
        json={"variables": {"city": "Rome"}},
        headers=viewer.headers,
    )
    assert resp.status_code == 403
    assert (await client.get(f"{prompts(t)}/{pid}", headers=viewer.headers)).status_code == 200


async def test_prompts_are_tenant_isolated(app: FastAPI, client: httpx.AsyncClient) -> None:
    acme = await create_tenant(app, client, "acme")
    globex = await create_tenant(app, client, "globex")
    pid, _ = await make_prompt(client, acme)
    other = globex.owner.headers
    for path in (
        f"{prompts(acme)}/{pid}",
        f"{prompts(acme)}/{pid}/versions",
        f"/admin/v1/orgs/{globex.org_id}/projects/{globex.project_id}/prompts/{pid}",
    ):
        resp = await client.get(path, headers=other)
        assert resp.status_code in (403, 404), path
    globex_key = await gateway(app, client, globex)
    resp = await chat(
        client, globex_key, modelmesh={"prompt": {"name": "weather", "variables": {"city": "x"}}}
    )
    assert resp.status_code == 404


# --- evaluation ----------------------------------------------------------------------------


async def test_evaluation_target_renders_prompt_with_case_variables(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    t = await create_tenant(app, client, "acme")
    pid, v1 = await make_prompt(client, t)
    cities = ["Oslo", "Lima", "Pune"]
    ds = await make_dataset(
        client,
        t,
        [
            {"input": {"variables": {"city": c}}, "reference": f"Echo: Weather in {c}, short"}
            for c in cities
        ],
        name="cities",
    )
    # A target without a prompt cannot run variables-only cases.
    resp = await client.post(
        f"{base(t)}/eval-runs",
        json={
            "name": "bad",
            "dataset_id": ds,
            "targets": [{"label": "plain", "model": "mock/echo"}],
            "metrics": [{"name": "exact_match"}],
        },
        headers=t.owner.headers,
    )
    assert resp.status_code == 400
    assert "variables" in resp.json()["error"]["message"]

    resp = await client.post(
        f"{base(t)}/eval-runs",
        json={
            "name": "prompt run",
            "dataset_id": ds,
            "targets": [{"label": "weather", "prompt": {"name": "weather"}}],
            "metrics": [{"name": "exact_match"}],
        },
        headers=t.owner.headers,
    )
    assert resp.status_code == 201, resp.text
    run = resp.json()
    assert run["targets"][0]["model"] == "mock/echo"  # the version's default model
    assert run["targets"][0]["prompt_version_id"] == v1["id"]  # label pinned at creation

    # Moving the label after creation does not change the run.
    await add_version(client, t, pid, "Changed {{city}}", publish=True)
    await client.put(
        f"{prompts(t)}/{pid}/labels/production", json={"version": 2}, headers=t.owner.headers
    )
    done = await run_to_end(app, client, t, run["id"])
    assert done["status"] == "completed", done
    report = (
        await client.get(f"{base(t)}/eval-runs/{run['id']}/report", headers=t.owner.headers)
    ).json()
    assert report["targets"][0]["metrics"]["exact_match"]["mean"] == 1.0
    async with app.state.db.sessionmaker() as s:
        target = await s.scalar(
            select(EvaluationRunTarget).where(EvaluationRunTarget.run_id == uuid.UUID(run["id"]))
        )
        logged = (
            await s.scalars(
                select(RequestLog.prompt_version_id).where(RequestLog.source == "evaluation")
            )
        ).all()
    assert target is not None
    assert str(target.prompt_version_id) == v1["id"]
    assert {str(x) for x in logged} == {v1["id"]}


async def test_listing_archiving_and_label_management(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    t = await create_tenant(app, client, "acme")
    h = t.owner.headers
    pid, _ = await make_prompt(client, t)
    await make_prompt(client, t, name="other", publish_label=None)
    listed = (await client.get(prompts(t), headers=h)).json()
    assert [(p["name"], p["latest_version"], p["labels"]) for p in listed] == [
        ("other", 1, {}),
        ("weather", 1, {"production": 1}),
    ]

    resp = await client.patch(
        f"{prompts(t)}/{pid}",
        json={"description": "City weather", "tags": ["a", "b"], "archived": True},
        headers=h,
    )
    assert resp.status_code == 200
    assert resp.json()["archived_at"] is not None
    assert resp.json()["tags"] == ["a", "b"]
    assert [p["name"] for p in (await client.get(prompts(t), headers=h)).json()] == ["other"]
    archived = (await client.get(f"{prompts(t)}?include_archived=true", headers=h)).json()
    assert len(archived) == 2

    await client.put(f"{prompts(t)}/{pid}/labels/staging", json={"version": 1}, headers=h)
    labels = (await client.get(f"{prompts(t)}/{pid}/labels", headers=h)).json()
    assert [(lb["label"], lb["version"]) for lb in labels] == [("production", 1), ("staging", 1)]
    versions = (await client.get(f"{prompts(t)}/{pid}/versions", headers=h)).json()
    assert [v["version"] for v in versions] == [1]
    assert (await client.get(f"{prompts(t)}/{pid}/versions/1", headers=h)).status_code == 200
    assert (await client.get(f"{prompts(t)}/{pid}/versions/9", headers=h)).status_code == 404

    resp = await client.delete(f"{prompts(t)}/{pid}/labels/staging", headers=h)
    assert resp.status_code == 204
    resp = await client.delete(f"{prompts(t)}/{pid}/labels/staging", headers=h)
    assert resp.status_code == 404
    resp = await client.put(f"{prompts(t)}/{pid}/labels/Bad Label", json={"version": 1}, headers=h)
    assert resp.status_code == 422
