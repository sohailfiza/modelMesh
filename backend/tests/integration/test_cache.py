"""Response cache end to end: exact (Redis) and semantic (pgvector) layers through the gateway."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update

from app.budgets.maintenance import run_once
from app.core.time import utcnow
from app.database.models import (
    AuditLog,
    LLMModel,
    RequestAttempt,
    RequestLog,
    SemanticCacheEntry,
    UsageRecord,
)
from tests.conftest import Tenant, signup_and_login
from tests.integration.test_gateway import setup
from tests.integration.test_projects_and_keys import add_member

pytestmark = pytest.mark.usefixtures("catalog")

QUESTION = "What is the capital of France?"


async def ask(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    content: str = QUESTION,
    *,
    model: str = "mock/echo",
    system: str | None = None,
    **body: Any,
) -> httpx.Response:
    messages = [{"role": "system", "content": system}] if system else []
    messages.append({"role": "user", "content": content})
    body.setdefault("temperature", 0)
    resp = await client.post(
        "/v1/chat/completions",
        json={"model": model, "messages": messages, **body},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp


async def set_org_cache(client: httpx.AsyncClient, tenant: Tenant, **cache: Any) -> None:
    resp = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}",
        json={"settings": {"cache": cache}},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 200, resp.text


async def log_row(app: FastAPI, resp: httpx.Response) -> RequestLog:
    async with app.state.db.sessionmaker() as s:
        row: RequestLog | None = await s.get(
            RequestLog, uuid.UUID(resp.headers["X-ModelMesh-Request-ID"])
        )
        assert row is not None
        return row


async def semantic_rows(app: FastAPI) -> int:
    async with app.state.db.sessionmaker() as s:
        return int(await s.scalar(select(func.count()).select_from(SemanticCacheEntry)) or 0)


async def purge(
    client: httpx.AsyncClient, tenant: Tenant, headers: dict[str, str] | None = None, **body: Any
) -> httpx.Response:
    return await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/cache/purge",
        json=body,
        headers=headers or tenant.owner.headers,
    )


# --- exact layer -------------------------------------------------------------------------


async def test_exact_hit_returns_cached_answer_without_a_provider_call(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _, headers = await setup(app, client)
    first = await ask(client, headers)
    assert first.headers["X-ModelMesh-Cache"] == "miss"
    assert first.json()["modelmesh"]["cache"] == {"result": "miss"}

    second = await ask(client, headers, user="someone-else")  # `user` is not part of the key
    assert second.headers["X-ModelMesh-Cache"] == "exact"
    assert second.headers["X-ModelMesh-Attempts"] == "0"
    body = second.json()
    assert (
        body["choices"][0]["message"]["content"] == first.json()["choices"][0]["message"]["content"]
    )
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["model"] == "mock/echo"
    assert body["usage"]["prompt_tokens"] == 0
    assert body["usage"]["completion_tokens"] == 0
    mm = body["modelmesh"]
    assert mm["cost_usd"] == "0"
    assert mm["attempts"] == 0
    assert mm["cache"] == {
        "result": "exact",
        "similarity": 1.0,
        "source_request_id": first.headers["X-ModelMesh-Request-ID"],
    }

    miss_row, hit_row = await log_row(app, first), await log_row(app, second)
    assert miss_row.cache_result == "miss"
    assert miss_row.cost_usd is not None
    assert miss_row.cost_usd > 0
    assert hit_row.cache_result == "exact"
    assert hit_row.cache_similarity == 1.0
    assert hit_row.final_provider == "mock"
    assert hit_row.final_model_id == miss_row.final_model_id
    assert hit_row.cost_usd == 0
    assert hit_row.input_tokens is None
    async with app.state.db.sessionmaker() as s:
        attempts = await s.scalar(
            select(func.count())
            .select_from(RequestAttempt)
            .where(RequestAttempt.request_id == hit_row.id)
        )
        usage = await s.scalar(
            select(func.count())
            .select_from(UsageRecord)
            .where(UsageRecord.request_id == hit_row.id)
        )
    assert attempts == 0
    assert usage == 0


async def test_sampled_requests_are_not_cached(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, headers = await setup(app, client)
    for _ in range(2):
        resp = await ask(client, headers, temperature=None)  # provider default = sampling
        assert "X-ModelMesh-Cache" not in resp.headers
        assert "cache" not in resp.json()["modelmesh"]
        assert (await log_row(app, resp)).cache_result is None


async def test_any_generation_parameter_change_is_a_miss(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _, headers = await setup(app, client)
    await ask(client, headers)
    assert (await ask(client, headers, max_tokens=7)).headers["X-ModelMesh-Cache"] == "miss"
    assert (await ask(client, headers, model="mock/lorem")).headers["X-ModelMesh-Cache"] == "miss"
    assert (await ask(client, headers, seed=3)).headers["X-ModelMesh-Cache"] == "miss"
    assert (await ask(client, headers)).headers["X-ModelMesh-Cache"] == "exact"


async def test_request_can_opt_out(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, headers = await setup(app, client)
    await ask(client, headers)
    resp = await ask(client, headers, modelmesh={"cache": {"mode": "off"}})
    assert "X-ModelMesh-Cache" not in resp.headers


async def test_streaming_miss_is_stored_and_hit_is_replayed(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _, headers = await setup(app, client)
    body = {
        "model": "mock/lorem",
        "messages": [{"role": "user", "content": QUESTION}],
        "temperature": 0,
        "max_tokens": 6,
        "stream": True,
        "stream_options": {"include_usage": True},
    }

    async def stream() -> tuple[httpx.Headers, list[dict[str, Any]]]:
        async with client.stream(
            "POST", "/v1/chat/completions", json=body, headers=headers
        ) as resp:
            assert resp.status_code == 200
            lines = [line async for line in resp.aiter_lines() if line.startswith("data: ")]
        assert lines[-1] == "data: [DONE]"
        return resp.headers, [json.loads(line[6:]) for line in lines[:-1]]

    def text(chunks: list[dict[str, Any]]) -> str:
        return "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])

    h1, miss = await stream()
    assert h1["X-ModelMesh-Cache"] == "miss"
    h2, hit = await stream()
    assert h2["X-ModelMesh-Cache"] == "exact"
    assert text(hit) == text(miss)
    assert len(text(hit).split()) == 6
    assert hit[0]["choices"][0]["delta"]["role"] == "assistant"
    finish = [c for c in hit if c["choices"] and c["choices"][0]["finish_reason"]]
    assert finish[0]["choices"][0]["finish_reason"] == "stop"
    assert hit[-1]["usage"]["completion_tokens"] == 0
    assert hit[-1]["modelmesh"]["cache"]["result"] == "exact"

    row = await log_row(app, httpx.Response(200, headers=h2))
    assert row.cache_result == "exact"
    assert row.stream is True
    assert row.ttft_ms is not None

    # `stream` is not part of the key: a non-streaming request is served from the same entry.
    plain = await ask(client, headers, model="mock/lorem", max_tokens=6)
    assert plain.headers["X-ModelMesh-Cache"] == "exact"
    assert plain.json()["choices"][0]["message"]["content"] == text(miss)


async def test_cache_is_isolated_between_tenants_and_projects(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    acme, acme_headers = await setup(app, client, "acme")
    _, globex_headers = await setup(app, client, "globex")
    await ask(client, acme_headers)
    assert (await ask(client, acme_headers)).headers["X-ModelMesh-Cache"] == "exact"
    assert (await ask(client, globex_headers)).headers["X-ModelMesh-Cache"] == "miss"

    project = await client.post(
        f"/admin/v1/orgs/{acme.org_id}/projects",
        json={"name": "second"},
        headers=acme.owner.headers,
    )
    key = await client.post(
        f"/admin/v1/orgs/{acme.org_id}/projects/{project.json()['id']}/api-keys",
        json={"name": "k"},
        headers=acme.owner.headers,
    )
    other_project = {"Authorization": f"Bearer {key.json()['key']}"}
    assert (await ask(client, other_project)).headers["X-ModelMesh-Cache"] == "miss"


async def test_model_opt_out_via_metadata(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, headers = await setup(app, client)
    async with app.state.db.sessionmaker() as s:
        model = await s.scalar(select(LLMModel).where(LLMModel.name == "echo"))
        assert model is not None
        model.metadata_ = {**model.metadata_, "cache_enabled": False}
        await s.commit()
    app.state.gateway.invalidate_caches()
    await ask(client, headers)
    resp = await ask(client, headers)
    assert "X-ModelMesh-Cache" not in resp.headers
    assert (await log_row(app, resp)).cache_result is None


async def test_rate_limits_still_apply_to_hits(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    resp = await client.put(
        f"/admin/v1/orgs/{tenant.org_id}/limits",
        json={"limits": [{"scope_type": "organization", "rpm": 2}]},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 200, resp.text
    await ask(client, headers)
    assert (await ask(client, headers)).headers["X-ModelMesh-Cache"] == "exact"
    third = await client.post(
        "/v1/chat/completions",
        json={
            "model": "mock/echo",
            "messages": [{"role": "user", "content": QUESTION}],
            "temperature": 0,
        },
        headers=headers,
    )
    assert third.status_code == 429


async def test_hits_do_not_touch_budgets(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    await ask(client, headers)
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/budgets",
        json={
            "scope_type": "project",
            "scope_id": tenant.project_id,
            "period": "monthly",
            "limit_usd": "0.0000001",
        },
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 201, resp.text
    # The budget is too small for any provider call, but a hit needs no reservation.
    assert (await ask(client, headers)).headers["X-ModelMesh-Cache"] == "exact"
    blocked = await client.post(
        "/v1/chat/completions",
        json={
            "model": "mock/echo",
            "messages": [{"role": "user", "content": "new question"}],
            "temperature": 0,
        },
        headers=headers,
    )
    assert blocked.status_code == 402


async def test_overview_reports_cache_hit_rate(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    await ask(client, headers)
    await ask(client, headers)
    await ask(client, headers, temperature=None)  # not eligible: excluded from the rate
    resp = await client.get(
        f"/admin/v1/orgs/{tenant.org_id}/analytics/overview", headers=tenant.owner.headers
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["cache_hit_rate"] == 0.5


# --- semantic layer --------------------------------------------------------------------------


async def test_semantic_hit_on_a_paraphrase_with_the_same_context(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    await set_org_cache(client, tenant, mode="semantic")
    app.state.gateway.invalidate_caches()

    first = await ask(client, headers)
    assert first.headers["X-ModelMesh-Cache"] == "miss"
    assert await semantic_rows(app) == 1

    # Different text (so a different exact key), same words for the lexical test embedder.
    similar = await ask(client, headers, "what is the capital of france")
    assert similar.headers["X-ModelMesh-Cache"] == "semantic"
    cache = similar.json()["modelmesh"]["cache"]
    assert cache["similarity"] >= 0.95
    assert cache["source_request_id"] == first.headers["X-ModelMesh-Request-ID"]
    assert similar.json()["choices"][0]["message"]["content"] == f"Echo: {QUESTION}"
    row = await log_row(app, similar)
    assert row.cache_result == "semantic"
    assert row.cache_similarity is not None
    assert row.cache_similarity >= 0.95

    unrelated = await ask(client, headers, "Write a haiku about autumn leaves")
    assert unrelated.headers["X-ModelMesh-Cache"] == "miss"

    # Same final question, different system prompt: the context must match exactly.
    other_context = await ask(client, headers, "what is the capital of france", system="Be brief.")
    assert other_context.headers["X-ModelMesh-Cache"] == "miss"

    async with app.state.db.sessionmaker() as s:
        hits = await s.scalar(
            select(SemanticCacheEntry.hit_count).where(
                SemanticCacheEntry.source_request_id
                == uuid.UUID(first.headers["X-ModelMesh-Request-ID"])
            )
        )
    assert hits == 1


async def test_semantic_threshold_and_exact_output_flag(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    await set_org_cache(client, tenant, mode="semantic", semantic_threshold=0.999)
    app.state.gateway.invalidate_caches()
    await ask(client, headers, "What is the capital city of France?")
    near = await ask(client, headers, "What is the capital of France?")
    assert near.headers["X-ModelMesh-Cache"] == "miss"  # similar, but below 0.999

    await set_org_cache(client, tenant, mode="semantic", semantic_threshold=0.5)
    app.state.gateway.invalidate_caches()
    strict = await ask(
        client,
        headers,
        "what is the capital city of france",
        modelmesh={"cache": {"exact_output_required": True}},
    )
    assert strict.headers["X-ModelMesh-Cache"] == "miss"
    # The strict request was still stored under its exact key (the flag only disables
    # approximation), so use a different spelling to reach the semantic layer.
    loose = await ask(client, headers, "WHAT is the capital city of France")
    assert loose.headers["X-ModelMesh-Cache"] == "semantic"


async def test_semantic_layer_unavailable_falls_back_to_exact(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, headers = await setup(app, client)
    await set_org_cache(client, tenant, mode="semantic")
    app.state.gateway.invalidate_caches()

    class Loading:
        model_id = "loading"
        dimensions = 384
        state = "loading"

        async def warm_up(self) -> None:
            return None

        async def embed(self, texts: list[str]) -> list[list[float]]:
            raise AssertionError("must not embed while loading")

    monkeypatch.setattr(app.state.gateway.cache, "embedder", Loading())
    first = await ask(client, headers)
    assert first.headers["X-ModelMesh-Cache"] == "miss"
    assert await semantic_rows(app) == 0
    assert (await ask(client, headers)).headers["X-ModelMesh-Cache"] == "exact"
    ready = await client.get("/ready")
    assert ready.json()["checks"]["semantic_cache"] == {"status": "ok", "embedder": "loading"}


async def test_expired_semantic_rows_are_ignored_and_deleted(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    await set_org_cache(client, tenant, mode="semantic")
    app.state.gateway.invalidate_caches()
    await ask(client, headers)
    async with app.state.db.sessionmaker() as s:
        await s.execute(
            update(SemanticCacheEntry).values(expires_at=utcnow() - timedelta(seconds=1))
        )
        await s.commit()
    # Expired semantic entries never match (the exact entry still does, so change the text).
    assert (await ask(client, headers, "what is the capital of france")).headers[
        "X-ModelMesh-Cache"
    ] == "miss"
    result = await run_once(
        app.state.gateway.admission.budgets, app.state.db.sessionmaker, reconcile=False
    )
    assert result.cache_rows_expired == 1
    assert await semantic_rows(app) == 1  # the fresh row from the miss above


# --- purge and settings ------------------------------------------------------------------------


async def test_purge_scopes(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    await set_org_cache(client, tenant, mode="semantic")
    app.state.gateway.invalidate_caches()

    await ask(client, headers)
    resp = await purge(client, tenant, scope="project", id=tenant.project_id)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"scope": "project", "id": tenant.project_id, "semantic_rows_deleted": 1}
    assert (await ask(client, headers)).headers["X-ModelMesh-Cache"] == "miss"

    async with app.state.db.sessionmaker() as s:
        echo = await s.scalar(select(LLMModel.id).where(LLMModel.name == "echo"))
    resp = await purge(client, tenant, scope="model", id=str(echo))
    assert resp.json()["semantic_rows_deleted"] == 1
    assert (await ask(client, headers)).headers["X-ModelMesh-Cache"] == "miss"

    resp = await purge(client, tenant, scope="organization")
    assert resp.json()["semantic_rows_deleted"] == 1
    assert (await ask(client, headers)).headers["X-ModelMesh-Cache"] == "miss"

    async with app.state.db.sessionmaker() as s:
        actions = (
            await s.scalars(select(AuditLog.action).where(AuditLog.action == "cache.purge"))
        ).all()
    assert len(actions) == 3


async def test_purge_is_tenant_scoped_and_admin_only(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    acme, acme_headers = await setup(app, client, "acme")
    globex, _ = await setup(app, client, "globex")
    await ask(client, acme_headers)

    # Another org's project id is not found, and nothing in acme is invalidated.
    resp = await purge(client, globex, scope="project", id=acme.project_id)
    assert resp.status_code == 404
    resp = await purge(client, globex, scope="organization")
    assert resp.status_code == 200
    assert (await ask(client, acme_headers)).headers["X-ModelMesh-Cache"] == "exact"

    dev = await signup_and_login(app, client, "dev@acme.example.com")
    await add_member(client, acme, "dev@acme.example.com", "developer")
    resp = await purge(client, acme, dev.headers, scope="organization")
    assert resp.status_code == 403

    assert (await purge(client, acme, scope="project")).status_code == 422


async def test_cache_settings_are_validated(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, _ = await setup(app, client)
    resp = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}",
        json={"settings": {"cache": {"mode": "always"}}},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["param"] == "settings.cache"
    resp = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}",
        json={"settings": {"cache": {"ttl_s": 0}}},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 400
    resp = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}",
        json={"settings": {"budget_fail_open": True}},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 200
    assert resp.json()["settings"]["budget_fail_open"] is True


async def test_project_settings_override_org(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    await set_org_cache(client, tenant, mode="exact")
    resp = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}",
        json={"settings": {"cache": {"mode": "off"}}},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 200, resp.text
    app.state.gateway.invalidate_caches()
    await ask(client, headers)
    assert "X-ModelMesh-Cache" not in (await ask(client, headers)).headers
