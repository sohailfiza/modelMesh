"""Request log browsing for the admin API (tenant-scoped)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.core.pagination import decode_cursor, encode_cursor
from app.database.models import RequestAttempt, RequestLog, RequestPayload, UsageRecord


def _summary(r: RequestLog) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "created_at": r.created_at.isoformat(),
        "project_id": str(r.project_id),
        "api_key_id": str(r.api_key_id) if r.api_key_id else None,
        "endpoint": r.endpoint,
        "requested_model": r.requested_model,
        "final_provider": r.final_provider,
        "final_model_id": str(r.final_model_id) if r.final_model_id else None,
        "status": r.status,
        "http_status": r.http_status,
        "error_code": r.error_code,
        "stream": r.stream,
        "cache_result": r.cache_result,
        "attempt_count": r.attempt_count,
        "fallback_used": r.fallback_used,
        "latency_ms": r.latency_ms,
        "ttft_ms": r.ttft_ms,
        "input_tokens": r.input_tokens,
        "output_tokens": r.output_tokens,
        "usage_source": r.usage_source,
        "cost_usd": str(r.cost_usd) if r.cost_usd is not None else None,
    }


async def list_requests(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
    model_id: uuid.UUID | None = None,
    provider: str | None = None,
    status: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    r = RequestLog
    stmt = select(r).where(r.organization_id == organization_id)
    if project_id is not None:
        stmt = stmt.where(r.project_id == project_id)
    if model_id is not None:
        stmt = stmt.where(r.final_model_id == model_id)
    if provider is not None:
        stmt = stmt.where(r.final_provider == provider)
    if status is not None:
        stmt = stmt.where(r.status == status)
    if start is not None:
        stmt = stmt.where(r.created_at >= start)
    if end is not None:
        stmt = stmt.where(r.created_at < end)
    after = decode_cursor(cursor)
    if after is not None:
        stmt = stmt.where(r.id < after)  # UUIDv7: id order = creation order
    rows = (await session.scalars(stmt.order_by(r.id.desc()).limit(limit + 1))).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "data": [_summary(row) for row in rows],
        "next_cursor": encode_cursor(rows[-1].id) if more and rows else None,
    }


async def get_request(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    request_id: uuid.UUID,
    include_payload: bool = False,
) -> dict[str, Any]:
    """One request with attempts and usage. ``payload`` is the stored prompt and response when
    payload logging was on for it and ``include_payload`` (developer role or above) is set;
    otherwise ``null``. ``payload_stored`` says whether one exists, for every role."""
    row = await session.scalar(
        select(RequestLog).where(
            RequestLog.id == request_id, RequestLog.organization_id == organization_id
        )
    )
    if row is None:
        raise NotFoundError("Request not found.", code="request_not_found")
    attempts = (
        await session.scalars(
            select(RequestAttempt)
            .where(RequestAttempt.request_id == row.id)
            .order_by(RequestAttempt.attempt_no)
        )
    ).all()
    usage = (
        await session.scalars(
            select(UsageRecord).where(UsageRecord.request_id == row.id).order_by(UsageRecord.id)
        )
    ).all()
    # An expired payload is not shown even before the hourly retention job deletes it.
    payload = await session.scalar(
        select(RequestPayload).where(
            RequestPayload.request_id == row.id,
            RequestPayload.organization_id == organization_id,
            RequestPayload.expires_at > func.now(),
        )
    )
    return {
        **_summary(row),
        "payload_stored": payload is not None,
        "payload": {
            "request": payload.request_body,
            "response": payload.response_body,
            "expires_at": payload.expires_at.isoformat(),
        }
        if payload is not None and include_payload
        else None,
        "client_request_id": row.client_request_id,
        "end_user": row.end_user,
        "error_type": row.error_type,
        "gateway_overhead_ms": row.gateway_overhead_ms,
        "cached_input_tokens": row.cached_input_tokens,
        "routing_decision": row.routing_decision,
        "metadata": row.metadata_,
        "attempts": [
            {
                "attempt_no": a.attempt_no,
                "provider": a.provider,
                "model_id": str(a.model_id) if a.model_id else None,
                "outcome": a.outcome,
                "error_kind": a.error_kind,
                "http_status": a.http_status,
                "latency_ms": a.latency_ms,
                "retry_delay_ms": a.retry_delay_ms,
                "possibly_billed": a.possibly_billed,
                "started_at": a.started_at.isoformat(),
            }
            for a in attempts
        ],
        "usage": [
            {
                "id": str(u.id),
                "attempt_id": str(u.attempt_id) if u.attempt_id else None,
                "provider": u.provider,
                "model_id": str(u.model_id) if u.model_id else None,
                "input_tokens": u.input_tokens,
                "output_tokens": u.output_tokens,
                "cached_input_tokens": u.cached_input_tokens,
                "cache_write_tokens": u.cache_write_tokens,
                "usage_source": u.usage_source,
                "pricing_id": str(u.pricing_id) if u.pricing_id else None,
                "cost_usd": str(u.cost_usd) if u.cost_usd is not None else None,
                "original_cost_usd": str(u.original_cost_usd)
                if u.original_cost_usd is not None
                else None,
                "recalculated_at": u.recalculated_at.isoformat() if u.recalculated_at else None,
            }
            for u in usage
        ],
    }
