"""Usage, cost and latency analytics computed from persisted rows (API_DESIGN §5).

Every figure comes from ``requests`` (one row per gateway call, with denormalized tokens and
cost) or ``request_attempts``. Nothing is sampled or extrapolated; the query window is echoed in
every response. Callers pass an organization id that the API layer has already authorized, and
every query filters on it first (tenant isolation).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidRequestError
from app.core.time import utcnow
from app.database.models import LLMModel, Provider, RequestAttempt, RequestLog

GroupBy = Literal["day", "month", "model", "provider", "project", "api_key"]
MAX_RANGE = timedelta(days=400)
DEFAULT_RANGE = timedelta(days=30)


@dataclass(frozen=True, slots=True)
class Window:
    start: datetime
    end: datetime

    @classmethod
    def parse(cls, start: datetime | None, end: datetime | None) -> Window:
        end = end or utcnow()
        start = start or end - DEFAULT_RANGE
        if start >= end:
            raise InvalidRequestError("'from' must be earlier than 'to'.", code="invalid_range")
        if end - start > MAX_RANGE:
            raise InvalidRequestError(
                f"The window may span at most {MAX_RANGE.days} days.", code="invalid_range"
            )
        return cls(start, end)

    def as_dict(self) -> dict[str, str]:
        return {"from": self.start.isoformat(), "to": self.end.isoformat()}


@dataclass(frozen=True, slots=True)
class Filters:
    organization_id: uuid.UUID
    project_id: uuid.UUID | None = None
    api_key_id: uuid.UUID | None = None
    provider: str | None = None
    model_id: uuid.UUID | None = None

    def where(self, window: Window) -> list[ColumnElement[bool]]:
        r = RequestLog
        cond: list[ColumnElement[bool]] = [
            r.organization_id == self.organization_id,
            r.created_at >= window.start,
            r.created_at < window.end,
        ]
        if self.project_id is not None:
            cond.append(r.project_id == self.project_id)
        if self.api_key_id is not None:
            cond.append(r.api_key_id == self.api_key_id)
        if self.provider is not None:
            cond.append(r.final_provider == self.provider)
        if self.model_id is not None:
            cond.append(r.final_model_id == self.model_id)
        return cond


def _bucket(group_by: GroupBy) -> Any:
    r = RequestLog
    match group_by:
        case "day":
            return func.date_trunc("day", r.created_at, "UTC")
        case "month":
            return func.date_trunc("month", r.created_at, "UTC")
        case "model":
            return r.final_model_id
        case "provider":
            return r.final_provider
        case "project":
            return r.project_id
        case "api_key":
            return r.api_key_id


def _aggregates() -> list[ColumnElement[Any]]:
    r = RequestLog
    return [
        func.count().label("requests"),
        func.count().filter(r.status == "success").label("success"),
        func.count().filter(r.status == "error").label("errors"),
        func.coalesce(func.sum(r.input_tokens), 0).label("input_tokens"),
        func.coalesce(func.sum(r.output_tokens), 0).label("output_tokens"),
        func.coalesce(func.sum(r.cost_usd), 0).label("cost_usd"),
        func.count().filter(r.usage_source == "estimated").label("estimated_usage"),
    ]


async def _model_refs(session: AsyncSession, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = await session.execute(
        select(LLMModel.id, Provider.slug, LLMModel.name)
        .join(Provider, Provider.id == LLMModel.provider_id)
        .where(LLMModel.id.in_(ids))
    )
    return {row.id: f"{row.slug}/{row.name}" for row in rows}


def _bucket_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    return str(value)


async def usage_series(
    session: AsyncSession, filters: Filters, window: Window, group_by: GroupBy
) -> list[dict[str, Any]]:
    bucket = _bucket(group_by).label("bucket")
    stmt: Select[Any] = (
        select(bucket, *_aggregates())
        .where(*filters.where(window))
        .group_by(bucket)
        .order_by(bucket)
    )
    rows = (await session.execute(stmt)).all()
    refs = (
        await _model_refs(session, {r.bucket for r in rows if r.bucket is not None})
        if group_by == "model"
        else {}
    )
    out = []
    for row in rows:
        cost = Decimal(row.cost_usd)
        item: dict[str, Any] = {
            "bucket": _bucket_value(row.bucket),
            "requests": row.requests,
            "success": row.success,
            "errors": row.errors,
            "input_tokens": int(row.input_tokens),
            "output_tokens": int(row.output_tokens),
            "total_tokens": int(row.input_tokens) + int(row.output_tokens),
            "cost_usd": str(cost),
            "cost_per_success_usd": str(cost / row.success) if row.success else None,
            "estimated_usage_requests": row.estimated_usage,
        }
        if group_by == "model" and row.bucket is not None:
            item["label"] = refs.get(row.bucket, str(row.bucket))
        out.append(item)
    return out


async def overview(session: AsyncSession, filters: Filters, window: Window) -> dict[str, Any]:
    r = RequestLog
    where = filters.where(window)
    totals = (
        await session.execute(
            select(
                *_aggregates(),
                func.count().filter(r.status == "cancelled").label("cancelled"),
                func.avg(r.latency_ms).filter(r.status == "success").label("avg_latency"),
                func.percentile_cont(0.95)
                .within_group(r.latency_ms)
                .filter(r.status == "success")
                .label("p95_latency"),
                func.count().filter(r.cache_result.in_(("exact", "semantic"))).label("cache_hits"),
                # Bypassed requests (cache unavailable) are not lookups and do not dilute the rate.
                func.count()
                .filter(r.cache_result.in_(("miss", "exact", "semantic")))
                .label("cache_lookups"),
                func.count().filter(r.fallback_used.is_(True)).label("fallbacks"),
            ).where(*where)
        )
    ).one()
    models = (
        await session.execute(
            select(r.final_model_id, func.count().label("n"))
            .where(*where, r.final_model_id.is_not(None))
            .group_by(r.final_model_id)
            .order_by(func.count().desc())
            .limit(20)
        )
    ).all()
    refs = await _model_refs(session, {m.final_model_id for m in models})
    return {
        "window": window.as_dict(),
        "requests": totals.requests,
        "success": totals.success,
        "errors": totals.errors,
        "cancelled": totals.cancelled,
        "fallbacks": totals.fallbacks,
        "avg_latency_ms": round(float(totals.avg_latency), 1) if totals.avg_latency else None,
        "p95_latency_ms": round(float(totals.p95_latency), 1) if totals.p95_latency else None,
        "input_tokens": int(totals.input_tokens),
        "output_tokens": int(totals.output_tokens),
        "cost_usd": str(Decimal(totals.cost_usd)),
        "estimated_usage_requests": totals.estimated_usage,
        # None when no request was eligible for the cache in the window, never a made-up zero.
        "cache_hit_rate": (totals.cache_hits / totals.cache_lookups)
        if totals.cache_lookups
        else None,
        "model_distribution": [
            {
                "model_id": str(m.final_model_id),
                "model": refs.get(m.final_model_id),
                "requests": m.n,
            }
            for m in models
        ],
        "provider_availability": await provider_availability(session, filters, window),
    }


async def provider_availability(
    session: AsyncSession, filters: Filters, window: Window
) -> list[dict[str, Any]]:
    """Share of provider attempts that succeeded, per provider, over the window. Attempts
    skipped by an open circuit or a budget are not calls and are excluded."""
    a = RequestAttempt
    cond = [
        a.organization_id == filters.organization_id,
        a.started_at >= window.start,
        a.started_at < window.end,
        a.outcome.in_(("success", "error")),
    ]
    if filters.provider is not None:
        cond.append(a.provider == filters.provider)
    rows = (
        await session.execute(
            select(
                a.provider,
                func.count().label("attempts"),
                func.count().filter(a.outcome == "success").label("ok"),
            )
            .where(*cond)
            .group_by(a.provider)
            .order_by(a.provider)
        )
    ).all()
    return [
        {
            "provider": row.provider,
            "attempts": row.attempts,
            "successful": row.ok,
            "success_rate": round(row.ok / row.attempts, 4) if row.attempts else None,
        }
        for row in rows
    ]


async def latency(session: AsyncSession, filters: Filters, window: Window) -> list[dict[str, Any]]:
    r = RequestLog

    def pct(column: Any, q: float, label: str) -> ColumnElement[Any]:
        return func.percentile_cont(q).within_group(column).label(label)

    rows = (
        await session.execute(
            select(
                r.final_model_id,
                func.count().label("n"),
                pct(r.latency_ms, 0.5, "p50"),
                pct(r.latency_ms, 0.95, "p95"),
                pct(r.latency_ms, 0.99, "p99"),
                func.percentile_cont(0.5)
                .within_group(r.ttft_ms)
                .filter(r.stream.is_(True))
                .label("ttft_p50"),
                func.percentile_cont(0.95)
                .within_group(r.ttft_ms)
                .filter(r.stream.is_(True))
                .label("ttft_p95"),
                pct(r.gateway_overhead_ms, 0.5, "overhead_p50"),
                pct(r.gateway_overhead_ms, 0.95, "overhead_p95"),
            )
            .where(*filters.where(window), r.status == "success", r.final_model_id.is_not(None))
            .group_by(r.final_model_id)
            .order_by(func.count().desc())
        )
    ).all()
    refs = await _model_refs(session, {row.final_model_id for row in rows})

    def ms(v: Any) -> float | None:
        return round(float(v), 1) if v is not None else None

    return [
        {
            "model_id": str(row.final_model_id),
            "model": refs.get(row.final_model_id),
            "requests": row.n,
            "latency_ms": {"p50": ms(row.p50), "p95": ms(row.p95), "p99": ms(row.p99)},
            "ttft_ms": {"p50": ms(row.ttft_p50), "p95": ms(row.ttft_p95)},
            "gateway_overhead_ms": {"p50": ms(row.overhead_p50), "p95": ms(row.overhead_p95)},
        }
        for row in rows
    ]
