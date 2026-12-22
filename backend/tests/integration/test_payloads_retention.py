"""Opt-in payload logging (redaction, truncation, role gating, project override) and the
retention job (only configured data is deleted, tenants are independent, purges are audited)."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update

from app.core.time import utcnow
from app.database.models import AuditLog, RequestLog, RequestPayload, UsageRecord
from app.gateway.payloads import MAX_STRING_CHARS
from app.retention.purge import purge
from tests.conftest import Tenant, create_api_key, create_tenant, create_user, login
from tests.integration.test_projects_and_keys import add_member

pytestmark = pytest.mark.usefixtures("catalog")

SECRET = "sk-" + "A1b2C3d4" * 4


async def _setup(
    app: FastAPI, client: httpx.AsyncClient, name: str
) -> tuple[Tenant, dict[str, str]]:
    tenant = await create_tenant(app, client, name)
    key = await create_api_key(client, tenant)
    return tenant, {"Authorization": f"Bearer {key['key']}"}


async def _org_settings(
    app: FastAPI, client: httpx.AsyncClient, tenant: Tenant, settings: dict[str, Any]
) -> httpx.Response:
    resp = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}", json={"settings": settings}, headers=tenant.owner.headers
    )
    app.state.gateway.invalidate_caches()
    return resp


async def _chat(client: httpx.AsyncClient, headers: dict[str, str], **body: Any) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "mock/echo", "messages": [{"role": "user", "content": "hi"}], **body},
    )


async def _detail(
    client: httpx.AsyncClient,
    tenant: Tenant,
    request_id: str,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    resp = await client.get(
        f"/admin/v1/orgs/{tenant.org_id}/requests/{request_id}",
        headers=headers or tenant.owner.headers,
    )
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()
    return data


async def test_payloads_are_off_by_default(app: FastAPI, client: httpx.AsyncClient) -> None:
    tenant, headers = await _setup(app, client, "acme")
    resp = await _chat(client, headers)
    detail = await _detail(client, tenant, resp.json()["modelmesh"]["request_id"])
    assert detail["payload_stored"] is False
    assert detail["payload"] is None
    async with app.state.db.sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RequestPayload)) == 0


async def test_enabled_payloads_are_redacted_truncated_and_role_gated(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await _setup(app, client, "acme")
    resp = await _org_settings(app, client, tenant, {"payload_logging": {"enabled": True}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["settings"]["payload_logging"] == {"enabled": True, "retention_days": 30}

    long_text = "x" * (MAX_STRING_CHARS + 500)
    resp = await _chat(
        client,
        headers,
        messages=[
            {"role": "system", "content": long_text},
            {"role": "user", "content": f"my key is {SECRET} please"},
        ],
        modelmesh={"metadata": {"api_key": "plain-value", "ticket": "T-1"}},
    )
    assert resp.status_code == 200, resp.text
    request_id = resp.json()["modelmesh"]["request_id"]

    detail = await _detail(client, tenant, request_id)
    assert detail["payload_stored"] is True
    payload = detail["payload"]
    blob = json.dumps(payload)
    assert SECRET not in blob
    assert "my key is [REDACTED] please" in blob
    assert payload["request"]["modelmesh"]["metadata"] == {"api_key": "[REDACTED]", "ticket": "T-1"}
    system = payload["request"]["messages"][0]["content"]
    assert system.endswith("…[truncated 500 chars]")
    assert payload["response"]["content"] == "Echo: my key is [REDACTED] please"
    assert payload["response"]["finish_reason"] == "stop"

    # Viewers learn that a payload exists but cannot read it.
    await create_user(app, "viewer@acme.example.com")
    await add_member(client, tenant, "viewer@acme.example.com", "viewer")
    viewer = await login(client, "viewer@acme.example.com")
    as_viewer = await _detail(client, tenant, request_id, viewer.headers)
    assert as_viewer["payload_stored"] is True
    assert as_viewer["payload"] is None

    async with app.state.db.sessionmaker() as s:
        row = await s.get(RequestPayload, uuid.UUID(request_id))
        assert row is not None
        expected = utcnow() + timedelta(days=30)
        assert abs((row.expires_at - expected).total_seconds()) < 120

    # Expired but not yet purged: no longer readable.
    async with app.state.db.sessionmaker() as s:
        await s.execute(
            update(RequestPayload)
            .where(RequestPayload.request_id == uuid.UUID(request_id))
            .values(expires_at=utcnow() - timedelta(seconds=1))
        )
        await s.commit()
    expired = await _detail(client, tenant, request_id)
    assert expired["payload_stored"] is False
    assert expired["payload"] is None


async def test_project_setting_overrides_org_and_streams_and_errors_are_stored(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    tenant, headers = await _setup(app, client, "acme")
    await _org_settings(
        app, client, tenant, {"payload_logging": {"enabled": True, "retention_days": 7}}
    )

    # Streaming: the accumulated text is stored.
    resp = await _chat(client, headers, stream=True)
    assert resp.status_code == 200
    request_id = resp.headers["X-ModelMesh-Request-ID"]
    detail = await _detail(client, tenant, request_id)
    assert detail["payload"]["response"]["content"] == "Echo: hi"

    # Errors: the request is stored with the outcome.
    resp = await _chat(client, headers, model="mock/down")
    assert resp.status_code >= 500
    detail = await _detail(client, tenant, resp.headers["X-ModelMesh-Request-ID"])
    assert detail["payload"]["response"] == {"status": "error"}
    assert detail["payload"]["request"]["model"] == "mock/down"

    # A project can opt out even when the organization opts in.
    patch = await client.patch(
        f"/admin/v1/orgs/{tenant.org_id}/projects/{tenant.project_id}",
        json={"settings": {"payload_logging": {"enabled": False}}},
        headers=tenant.owner.headers,
    )
    assert patch.status_code == 200, patch.text
    app.state.gateway.invalidate_caches()
    resp = await _chat(client, headers)
    detail = await _detail(client, tenant, resp.json()["modelmesh"]["request_id"])
    assert detail["payload_stored"] is False


@pytest.mark.parametrize(
    ("org_settings", "param"),
    [
        ({"payload_logging": {"enabled": True, "retention_days": 0}}, "settings.payload_logging"),
        ({"payload_logging": {"enabled": True, "extra": 1}}, "settings.payload_logging"),
        ({"retention_days": 10}, "settings.retention_days"),
        ({"retention_days": "90"}, "settings.retention_days"),
        ({"audit_retention_days": 30}, "settings.audit_retention_days"),
    ],
)
async def test_invalid_privacy_settings_are_rejected(
    app: FastAPI, client: httpx.AsyncClient, org_settings: dict[str, Any], param: str
) -> None:
    tenant = await create_tenant(app, client, "acme")
    resp = await _org_settings(app, client, tenant, org_settings)
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["param"] == param


async def _age_rows(app: FastAPI, org_id: str, days: int) -> None:
    """Backdate every request and audit row of an organization."""
    then = utcnow() - timedelta(days=days)
    async with app.state.db.sessionmaker() as s:
        await s.execute(
            update(RequestLog)
            .where(RequestLog.organization_id == uuid.UUID(org_id))
            .values(created_at=then)
        )
        await s.execute(
            update(AuditLog)
            .where(AuditLog.organization_id == uuid.UUID(org_id))
            .values(created_at=then)
        )
        await s.commit()


async def _counts(app: FastAPI, org_id: str) -> tuple[int, int, int, int]:
    org = uuid.UUID(org_id)
    async with app.state.db.sessionmaker() as s:
        requests = await s.scalar(select(func.count()).where(RequestLog.organization_id == org))
        usage = await s.scalar(select(func.count()).where(UsageRecord.organization_id == org))
        payloads = await s.scalar(select(func.count()).where(RequestPayload.organization_id == org))
        audits = await s.scalar(
            select(func.count()).where(
                AuditLog.organization_id == org, AuditLog.action != "retention.purge"
            )
        )
    return int(requests or 0), int(usage or 0), int(payloads or 0), int(audits or 0)


async def test_retention_purges_only_what_was_configured(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    keep, keep_headers = await _setup(app, client, "keeper")
    prune, prune_headers = await _setup(app, client, "pruner")
    await _org_settings(
        app,
        client,
        prune,
        {"payload_logging": {"enabled": True}, "retention_days": 31, "audit_retention_days": 90},
    )
    await _org_settings(app, client, keep, {"payload_logging": {"enabled": True}})
    for headers in (keep_headers, prune_headers):
        for _ in range(3):
            assert (await _chat(client, headers)).status_code == 200
    await _age_rows(app, keep.org_id, 400)
    await _age_rows(app, prune.org_id, 400)
    # One recent request in the pruned org must survive.
    assert (await _chat(client, prune_headers)).status_code == 200

    before_keep = await _counts(app, keep.org_id)
    result = await purge(app.state.db.sessionmaker, batch=2)  # small batches: exercises looping

    assert result.requests == {uuid.UUID(prune.org_id): 3}
    assert await _counts(app, keep.org_id) == before_keep  # nothing configured, nothing deleted
    requests, usage, payloads, audits = await _counts(app, prune.org_id)
    assert (requests, usage, payloads) == (1, 1, 1)  # attempts, usage and payloads cascade
    assert audits == 0
    async with app.state.db.sessionmaker() as s:
        entry = await s.scalar(
            select(AuditLog).where(
                AuditLog.organization_id == uuid.UUID(prune.org_id),
                AuditLog.action == "retention.purge",
            )
        )
    assert entry is not None
    assert entry.changes["requests"]["deleted"] == 3
    assert entry.changes["audit_logs"]["deleted"] == result.audit_logs[uuid.UUID(prune.org_id)]

    # Expired payloads go regardless of request retention.
    async with app.state.db.sessionmaker() as s:
        await s.execute(update(RequestPayload).values(expires_at=utcnow() - timedelta(seconds=1)))
        await s.commit()
    result = await purge(app.state.db.sessionmaker)
    assert result.payloads == before_keep[2] + 1
    assert result.requests == {}
