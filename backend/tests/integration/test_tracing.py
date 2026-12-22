"""Tracing: the gateway produces one connected trace per request (server, routing, admission,
cache, provider attempts, database and Redis spans), and no span carries prompt or completion
text, client metadata, end-user ids or credentials."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app.core.settings import Settings
from app.observability.tracing import install_tracer_provider
from app.workers.queue import ClaimedJob
from app.workers.worker import Worker
from tests.integration.test_gateway import create_policy, setup

pytestmark = pytest.mark.usefixtures("catalog")

_exporter = InMemorySpanExporter()
_installed = False


@pytest.fixture
def spans(settings: Settings, app: FastAPI) -> Iterator[InMemorySpanExporter]:
    global _installed
    if not _installed:
        install_tracer_provider(settings, extra_processor=SimpleSpanProcessor(_exporter))
        _installed = True
    _exporter.clear()
    yield _exporter
    _exporter.clear()


def _values(span: ReadableSpan) -> list[str]:
    out = [span.name]
    out += [str(v) for v in (span.attributes or {}).values()]
    for event in span.events:
        out.append(event.name)
        out += [str(v) for v in (event.attributes or {}).values()]
    return out


def _trace_of(spans: list[ReadableSpan], request_id: str) -> list[ReadableSpan]:
    root = next(s for s in spans if (s.attributes or {}).get("modelmesh.request_id") == request_id)
    assert root.context is not None
    return [
        s for s in spans if s.context is not None and s.context.trace_id == root.context.trace_id
    ]


async def test_request_trace_has_connected_spans_and_no_content(
    app: FastAPI, client: httpx.AsyncClient, spans: InMemorySpanExporter
) -> None:
    _, headers = await setup(app, client)
    secret = f"canary-{uuid.uuid4().hex}"
    resp = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "mock/echo",
            "messages": [
                {"role": "system", "content": f"sys {secret}"},
                {"role": "user", "content": f"hello {secret}"},
            ],
            "user": f"user-{secret}",
            "temperature": 0,
            "modelmesh": {"metadata": {"note": secret}},
        },
    )
    assert resp.status_code == 200, resp.text
    assert secret in resp.text  # the echo reply contains it, so it was available to leak
    request_id = resp.json()["modelmesh"]["request_id"]

    trace = _trace_of(list(spans.get_finished_spans()), request_id)
    names = [s.name for s in trace]
    for expected in (
        "modelmesh.route",
        "modelmesh.rate_limit",
        "modelmesh.cache.lookup",
        "modelmesh.budget.open",
        "modelmesh.provider.attempt",
    ):
        assert expected in names, names
    assert any((s.attributes or {}).get("db.system") == "postgresql" for s in trace), names
    assert any((s.attributes or {}).get("db.system") == "redis" for s in trace), names

    root = next(s for s in trace if (s.attributes or {}).get("modelmesh.request_id"))
    attrs = dict(root.attributes or {})
    assert attrs["modelmesh.status"] == "success"
    assert attrs["modelmesh.final_provider"] == "mock"
    assert attrs["modelmesh.cache_result"] == "miss"
    route = next(s for s in trace if s.name == "modelmesh.route")
    assert (route.attributes or {})["modelmesh.routing.primary"] == "mock/echo"
    attempt = next(s for s in trace if s.name == "modelmesh.provider.attempt")
    assert (attempt.attributes or {})["modelmesh.outcome"] == "success"

    # Nothing the client sent or received as content, and no credential, appears on any span.
    key = headers["Authorization"].removeprefix("Bearer ")
    for s in spans.get_finished_spans():
        for value in _values(s):
            assert secret not in value, (s.name, value)
            assert key not in value, (s.name, value)


async def test_failed_attempts_are_error_spans(
    app: FastAPI, client: httpx.AsyncClient, spans: InMemorySpanExporter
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
    resp = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "resilient", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200, resp.text
    trace = _trace_of(list(spans.get_finished_spans()), resp.json()["modelmesh"]["request_id"])
    attempts = sorted(
        (s for s in trace if s.name == "modelmesh.provider.attempt"),
        key=lambda s: (s.attributes or {})["modelmesh.attempt_no"],  # type: ignore[arg-type,return-value]
    )
    assert [(a.attributes or {})["modelmesh.outcome"] for a in attempts] == [
        "overloaded",
        "overloaded",
        "success",
    ]
    assert [a.status.status_code for a in attempts] == [
        StatusCode.ERROR,
        StatusCode.ERROR,
        StatusCode.UNSET,
    ]
    root = next(s for s in trace if (s.attributes or {}).get("modelmesh.request_id"))
    assert (root.attributes or {})["modelmesh.fallback_used"] is True


async def test_error_response_marks_the_request(
    app: FastAPI, client: httpx.AsyncClient, spans: InMemorySpanExporter
) -> None:
    _, headers = await setup(app, client)
    resp = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "mock/down", "messages": [{"role": "user", "content": "x"}]},
    )
    assert resp.status_code >= 400
    request_id = resp.headers["X-ModelMesh-Request-ID"]
    trace = _trace_of(list(spans.get_finished_spans()), request_id)
    root = next(s for s in trace if (s.attributes or {}).get("modelmesh.request_id"))
    assert (root.attributes or {})["modelmesh.status"] == "error"
    assert (root.attributes or {}).get("modelmesh.error_code")


class _Queue:
    lease_s = 30.0

    async def succeed(self, job_id: uuid.UUID, worker_id: str) -> bool:
        return True

    async def heartbeat(self, *args: Any) -> bool:
        return True


async def test_worker_job_span(spans: InMemorySpanExporter) -> None:
    ran = asyncio.Event()

    async def handler(job: ClaimedJob) -> None:
        ran.set()

    worker = Worker(_Queue(), {"demo.kind": handler}, concurrency=1)  # type: ignore[arg-type]
    job = ClaimedJob(
        id=uuid.uuid4(),
        kind="demo.kind",
        payload={},
        attempts=1,
        max_attempts=3,
        organization_id=None,
    )
    await worker._execute(job)
    assert ran.is_set()
    job_span = next(s for s in spans.get_finished_spans() if s.name == "modelmesh.job")
    attrs = dict(job_span.attributes or {})
    assert attrs["modelmesh.job_kind"] == "demo.kind"
    assert attrs["modelmesh.job_outcome"] == "succeeded"
