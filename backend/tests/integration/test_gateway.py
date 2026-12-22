"""End-to-end gateway tests against the in-process mock provider (no network, no paid keys)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.database.models import RequestAttempt, RequestLog
from tests.conftest import Tenant, create_api_key, create_tenant, signup_and_login

pytestmark = pytest.mark.usefixtures("catalog")

MESSAGES = [{"role": "user", "content": "Hi there"}]


async def setup(
    app: FastAPI, client: httpx.AsyncClient, name: str = "acme"
) -> tuple[Tenant, dict[str, str]]:
    tenant = await create_tenant(app, client, name)
    key = await create_api_key(client, tenant)
    return tenant, {"Authorization": f"Bearer {key['key']}"}


async def chat(client: httpx.AsyncClient, headers: dict[str, str], **body: Any) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions", json={"messages": MESSAGES, **body}, headers=headers
    )


async def test_non_streaming_completion(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    resp = await chat(client, headers, model="mock/echo")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == "mock/echo"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "Echo: Hi there"}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"]["completion_tokens"] == 3
    mm = body["modelmesh"]
    assert mm["provider"] == "mock"
    assert mm["attempts"] == 1
    assert mm["usage_source"] == "provider"
    assert mm["route"]["strategy"] == "explicit"
    assert "candidates" not in mm["route"]  # verbose only with debug scope
    assert resp.headers["X-ModelMesh-Model"] == "mock/echo"
    assert resp.headers["X-ModelMesh-Attempts"] == "1"
    assert resp.headers["X-ModelMesh-Route"].startswith("explicit; requested model mock/echo")
    request_id = uuid.UUID(resp.headers["X-ModelMesh-Request-ID"])
    assert mm["request_id"] == str(request_id)

    async with app.state.db.sessionmaker() as s:
        row = await s.get(RequestLog, request_id)
        assert row is not None
        assert row.status == "success"
        assert str(row.organization_id) == tenant.org_id
        assert row.final_provider == "mock"
        assert row.output_tokens == 3
        assert row.cost_usd is not None
        assert row.cost_usd > 0
        attempts = (
            await s.scalars(select(RequestAttempt).where(RequestAttempt.request_id == request_id))
        ).all()
        assert [a.outcome for a in attempts] == ["success"]


async def test_streaming_completion(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, headers = await setup(app, client)
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": "mock/lorem",
            "messages": MESSAGES,
            "max_tokens": 5,
            "stream": True,
            "stream_options": {"include_usage": True},
        },
        headers=headers,
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        lines = [line async for line in resp.aiter_lines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    chunks = [json.loads(line[6:]) for line in lines[:-1]]
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
    assert len(text.split()) == 5
    finish = [c for c in chunks if c["choices"] and c["choices"][0]["finish_reason"]]
    assert finish[0]["choices"][0]["finish_reason"] == "stop"
    usage_chunk = chunks[-1]
    assert usage_chunk["choices"] == []
    assert usage_chunk["usage"]["completion_tokens"] == 5
    assert usage_chunk["modelmesh"]["provider"] == "mock"


# --- helpers for policy-driven tests ----------------------------------------------------------


async def create_policy(client: httpx.AsyncClient, tenant: Tenant, **body: Any) -> dict[str, Any]:
    resp = await client.post(
        f"/admin/v1/orgs/{tenant.org_id}/routing-policies",
        json=body,
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


async def attempts_for(app: FastAPI, request_id: str) -> list[RequestAttempt]:
    async with app.state.db.sessionmaker() as s:
        return list(
            await s.scalars(
                select(RequestAttempt)
                .where(RequestAttempt.request_id == uuid.UUID(request_id))
                .order_by(RequestAttempt.attempt_no)
            )
        )


# --- routing, retry, fallback, circuit breaker -----------------------------------------------


async def test_alias_policy_falls_back_after_retries(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    await create_policy(
        client,
        tenant,
        name="resilient",
        strategy="priority",
        candidates=[
            {"model": "mock/down", "priority": 10},
            {"model": "mock/echo", "priority": 1},
        ],
    )
    resp = await chat(client, headers, model="resilient")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["model"] == "mock/echo"
    assert body["modelmesh"]["fallback"] is True
    assert body["modelmesh"]["attempts"] == 3  # 2 tries on mock/down + 1 on mock/echo
    attempts = await attempts_for(app, body["modelmesh"]["request_id"])
    assert [(a.outcome, a.error_kind) for a in attempts] == [
        ("error", "overloaded"),
        ("error", "overloaded"),
        ("success", None),
    ]
    assert attempts[0].retry_delay_ms is not None
    async with app.state.db.sessionmaker() as s:
        row = await s.get(RequestLog, uuid.UUID(body["modelmesh"]["request_id"]))
        assert row is not None
        assert row.fallback_used
        assert row.attempt_count == 3


async def test_circuit_opens_and_requests_skip_the_model(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _, headers = await setup(app, client)
    statuses = [(await chat(client, headers, model="mock/down")).status_code for _ in range(6)]
    assert statuses == [503] * 6 or set(statuses) <= {502, 503}
    # 6 requests x 2 attempts = 12 failures >= min_calls 10 -> open
    app.state.gateway.breaker.clear_local_mirror()
    resp = await chat(client, headers, model="mock/down")
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "no_eligible_model"
    assert "circuit_open" in resp.json()["error"]["message"]
    attempts = await attempts_for(app, resp.headers["X-ModelMesh-Request-ID"])
    assert attempts == []  # rejected by routing; no provider call


async def test_provider_errors_map_to_client_errors(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    admin = await signup_and_login(app, client, "root@platform.example.com", platform_admin=True)
    for name, behavior in [
        ("bad-request", "echo+error-400"),
        ("slow-timeout", "echo+timeout"),
        ("ratelimited", "echo+error-429"),
        ("garbage", "echo+invalid-response"),
    ]:
        resp = await client.post(
            "/admin/v1/models",
            json={
                "provider": "mock",
                "name": name,
                "provider_model_id": behavior,
                "context_window": 8000,
                "max_output_tokens": 1000,
            },
            headers=admin.headers,
        )
        assert resp.status_code == 201, resp.text
    await create_policy(
        client,
        tenant,
        name="fast-timeout",
        strategy="priority",
        candidates=[{"model": "mock/slow-timeout", "timeout_s": 0.2}],
    )
    expectations = {
        "mock/bad-request": (400, "provider_rejected_request"),
        "fast-timeout": (504, "provider_timeout"),
        "mock/ratelimited": (429, "provider_rate_limited"),
        "mock/garbage": (502, "provider_invalid_response"),
    }
    for model_name, (status, code) in expectations.items():
        resp = await chat(client, headers, model=model_name)
        assert (resp.status_code, resp.json()["error"]["code"]) == (status, code), model_name
    resp = await chat(client, headers, model="mock/ratelimited")
    assert "Retry-After" in resp.headers


async def test_unknown_and_unsupported_requests(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, headers = await setup(app, client)
    resp = await chat(client, headers, model="mock/nope")
    assert (resp.status_code, resp.json()["error"]["code"]) == (400, "unknown_model")
    resp = await chat(
        client,
        headers,
        model="mock/echo",
        response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": {}}},
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (400, "model_capability_missing")
    resp = await chat(client, headers, model="mock/echo", tools=[{"type": "function"}])
    assert resp.status_code == 422  # unknown parameters are rejected, not ignored
    resp = await chat(client, headers, model="mock/echo", max_tokens=999_999)
    assert (resp.status_code, resp.json()["error"]["code"]) == (400, "max_tokens_too_large")
    big = [{"role": "user", "content": "word " * 30_000}]
    resp = await client.post(
        "/v1/chat/completions", json={"model": "mock/echo", "messages": big}, headers=headers
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (400, "context_length_exceeded")


async def test_error_requests_are_logged(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, headers = await setup(app, client)
    resp = await chat(client, headers, model="mock/nope")
    async with app.state.db.sessionmaker() as s:
        row = await s.get(RequestLog, uuid.UUID(resp.headers["X-ModelMesh-Request-ID"]))
        assert row is not None
        assert (row.status, row.http_status, row.error_code) == ("error", 400, "unknown_model")


async def test_access_policy_restricts_models(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    resp = await client.put(
        f"/admin/v1/orgs/{tenant.org_id}/access-policy",
        json={"allowed_models": ["mock/echo", "mock/json"]},
        headers=tenant.owner.headers,
    )
    assert resp.status_code == 200, resp.text
    resp = await chat(client, headers, model="mock/lorem")
    assert (resp.status_code, resp.json()["error"]["code"]) == (403, "model_not_allowed")
    assert (await chat(client, headers, model="mock/echo")).status_code == 200
    models = await client.get("/v1/models", headers=headers)
    ids = [m["id"] for m in models.json()["data"]]
    assert ids == ["mock/echo", "mock/json"]
    # auto only considers permitted models
    resp = await chat(client, headers, model="auto")
    assert resp.json()["model"] in {"mock/echo", "mock/json"}


async def test_models_endpoint_lists_aliases(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    await create_policy(
        client, tenant, name="fast", strategy="lowest_latency", candidates=[{"model": "mock/echo"}]
    )
    data = (await client.get("/v1/models", headers=headers)).json()["data"]
    alias = next(m for m in data if m["id"] == "fast")
    assert alias["modelmesh"] == {
        "type": "alias",
        "strategy": "lowest_latency",
        "scope": "organization",
    }
    echo = next(m for m in data if m["id"] == "mock/echo")
    assert echo["modelmesh"]["capabilities"] == ["chat", "streaming"]


async def test_scopes_are_enforced(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant = await create_tenant(app, client, "acme")
    key = await create_api_key(client, tenant, scopes=["models:read"])
    headers = {"Authorization": f"Bearer {key['key']}"}
    resp = await chat(client, headers, model="mock/echo")
    assert (resp.status_code, resp.json()["error"]["code"]) == (403, "scope_missing")
    assert (await client.get("/v1/models", headers=headers)).status_code == 200
    resp = await chat(client, {"Authorization": "Bearer nope"}, model="mock/echo")
    assert resp.status_code == 401


async def test_debug_route_requires_scope(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    resp = await chat(client, headers, model="mock/echo", modelmesh={"debug": True})
    assert resp.status_code == 403
    key = await create_api_key(client, tenant, scopes=["chat", "debug"])
    resp = await chat(
        client,
        {"Authorization": f"Bearer {key['key']}"},
        model="mock/echo",
        modelmesh={"debug": True},
    )
    assert resp.status_code == 200
    assert resp.json()["modelmesh"]["route"]["candidates"][0]["model"] == "mock/echo"


async def test_client_routing_overrides(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await setup(app, client)
    await create_policy(
        client,
        tenant,
        name="flex",
        strategy="priority",
        allow_client_override=True,
        candidates=[
            {"model": "mock/json", "priority": 10},
            {"model": "mock/echo", "priority": 1},
        ],
    )
    resp = await chat(client, headers, model="flex")
    assert resp.json()["model"] == "mock/json"
    resp = await chat(
        client, headers, model="flex", modelmesh={"routing": {"strategy": "lowest_cost"}}
    )
    assert resp.json()["model"] == "mock/echo"
    resp = await chat(
        client, headers, model="flex", modelmesh={"routing": {"max_cost_usd": "0.0000000001"}}
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "no_eligible_model")


# --- idempotency -------------------------------------------------------------------------------


async def test_idempotent_replay(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, headers = await setup(app, client)
    h = {**headers, "Idempotency-Key": "order-42"}
    first = await chat(client, h, model="mock/echo")
    second = await chat(client, h, model="mock/echo")
    assert first.status_code == second.status_code == 200
    assert second.headers["X-ModelMesh-Idempotent-Replay"] == "true"
    assert second.json() == first.json()
    async with app.state.db.sessionmaker() as s:
        count = len((await s.scalars(select(RequestLog))).all())
    assert count == 1  # the replay created no new request/usage
    reused = await chat(client, h, model="mock/lorem")
    assert (reused.status_code, reused.json()["error"]["code"]) == (422, "idempotency_key_reused")


async def test_idempotency_in_progress_and_failure_release(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    store = app.state.gateway.chat._idempotency
    body = {"messages": MESSAGES, "model": "mock/echo"}
    from app.gateway.idempotency import fingerprint
    from app.gateway.schemas import GatewayChatRequest

    fp = fingerprint(
        GatewayChatRequest.model_validate(body).model_dump(mode="json", exclude_none=True)
    )
    assert await store.begin(uuid.UUID(tenant.org_id), "busy", fp) is None
    resp = await chat(client, {**headers, "Idempotency-Key": "busy"}, model="mock/echo")
    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "idempotency_in_progress")
    # a failed request releases its key so the client can retry
    failed = await chat(client, {**headers, "Idempotency-Key": "retry-me"}, model="mock/nope")
    assert failed.status_code == 400
    again = await chat(client, {**headers, "Idempotency-Key": "retry-me"}, model="mock/nope")
    assert again.status_code == 400  # not 409: the key was released
    stream = await chat(client, {**headers, "Idempotency-Key": "s"}, model="mock/echo", stream=True)
    assert (stream.status_code, stream.json()["error"]["code"]) == (
        400,
        "idempotency_not_supported",
    )


# --- streaming failure modes -------------------------------------------------------------------


async def test_stream_failure_before_first_event_is_a_json_error(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _, headers = await setup(app, client)
    resp = await chat(client, headers, model="mock/down", stream=True)
    assert resp.status_code in (502, 503)
    assert resp.headers["content-type"].startswith("application/json")


async def test_mid_stream_failure_sends_error_event(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _, headers = await setup(app, client)
    admin = await signup_and_login(app, client, "root@platform.example.com", platform_admin=True)
    await client.post(
        "/admin/v1/models",
        json={
            "provider": "mock",
            "name": "dropper",
            "provider_model_id": "lorem+abort-after-3",
            "context_window": 8000,
            "max_output_tokens": 1000,
        },
        headers=admin.headers,
    )
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={"model": "mock/dropper", "messages": MESSAGES, "stream": True},
        headers=headers,
    ) as resp:
        assert resp.status_code == 200
        request_id = resp.headers["X-ModelMesh-Request-ID"]
        lines = [line async for line in resp.aiter_lines() if line.startswith("data: ")]
    assert lines[-1] != "data: [DONE]"
    last = json.loads(lines[-1][6:])
    assert last["error"]["type"] == "provider_error"
    async with app.state.db.sessionmaker() as s:
        row = await s.get(RequestLog, uuid.UUID(request_id))
        assert row is not None
        assert row.status == "error"
        assert row.ttft_ms is not None
        # Text received before the drop is still accounted (estimated: no usage was reported).
        assert row.usage_source == "estimated"
        assert row.output_tokens is not None
        assert row.output_tokens > 0


async def test_stream_heartbeat(app: FastAPI, client: httpx.AsyncClient) -> None:
    _, headers = await setup(app, client)
    admin = await signup_and_login(app, client, "root@platform.example.com", platform_admin=True)
    await client.post(
        "/admin/v1/models",
        json={
            "provider": "mock",
            "name": "dribble",
            "provider_model_id": "lorem+tpt-150ms",
            "context_window": 8000,
            "max_output_tokens": 1000,
        },
        headers=admin.headers,
    )
    settings = app.state.gateway.chat._settings
    old = settings.stream_heartbeat_s
    object.__setattr__(settings, "stream_heartbeat_s", 0.05)
    try:
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={"model": "mock/dribble", "messages": MESSAGES, "stream": True, "max_tokens": 3},
            headers=headers,
        ) as resp:
            raw = [line async for line in resp.aiter_lines()]
    finally:
        object.__setattr__(settings, "stream_heartbeat_s", old)
    assert ": ping" in raw
    assert raw[-2] == "data: [DONE]" or "data: [DONE]" in raw


async def test_latency_strategy_uses_observed_latency(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await setup(app, client)
    await create_policy(
        client,
        tenant,
        name="fast",
        strategy="lowest_latency",
        candidates=[{"model": "mock/slow", "priority": 10}, {"model": "mock/echo", "priority": 1}],
    )
    stats = app.state.gateway.stats
    for _ in range(6):
        await stats.record("mock/slow", ok=True, latency_ms=900)
        await stats.record("mock/echo", ok=True, latency_ms=5)
    stats.clear_cache()
    resp = await chat(client, headers, model="fast")
    assert resp.json()["model"] == "mock/echo"
    assert "lowest_latency" in resp.headers["X-ModelMesh-Route"]
