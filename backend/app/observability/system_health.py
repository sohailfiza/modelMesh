"""Operational snapshot for the admin System Health page.

Everything here is read from live state: dependency checks (shared with ``/ready``), circuit
breaker state and the router's rolling per-model statistics (Redis, last
``WINDOW_MINUTES`` minutes, this deployment), and job-queue counts (Postgres). Nothing is
estimated. The snapshot is platform-wide and carries no tenant data; job details that may
mention a tenant (``last_error``) are only included for platform administrators.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utcnow
from app.database.models import Job
from app.gateway.container import Gateway
from app.routing.stats import WINDOW_MINUTES

RECENT_FAILURES = 10


async def model_health(gateway: Gateway) -> list[dict[str, Any]]:
    snapshot = await gateway.catalog.get()
    refs = [m.ref for m in snapshot.models]
    stats = await gateway.stats.get_many(refs)
    out = []
    for m in snapshot.models:
        st = stats.get(m.ref)
        out.append(
            {
                "ref": m.ref,
                "model_id": str(m.id),
                "provider": m.provider,
                "status": m.status,
                "provider_enabled": m.provider_enabled,
                "provider_configured": gateway.providers.has(m.provider),
                "circuit": str(await gateway.breaker.state(m.ref)),
                "window_minutes": WINDOW_MINUTES,
                "calls": st.calls if st else 0,
                "errors": st.errors if st else 0,
                "success_rate": st.success_rate if st else None,
                "latency_p50_ms": st.p50_ms if st else None,
                "latency_p95_ms": st.p95_ms if st else None,
                "latency_samples": st.samples if st else 0,
            }
        )
    return out


async def job_health(session: AsyncSession, *, include_errors: bool) -> dict[str, Any]:
    now = utcnow()
    since = now - timedelta(hours=24)
    j = Job
    active = dict(
        (
            await session.execute(
                select(j.status, func.count())
                .where(j.status.in_(("queued", "retry", "running")))
                .group_by(j.status)
            )
        ).all()
    )
    finished = dict(
        (
            await session.execute(
                select(j.status, func.count())
                .where(j.status.in_(("succeeded", "failed", "cancelled")), j.finished_at >= since)
                .group_by(j.status)
            )
        ).all()
    )
    oldest = await session.scalar(
        select(func.min(j.run_after)).where(j.status.in_(("queued", "retry")), j.run_after <= now)
    )
    by_kind = (
        await session.execute(
            select(
                j.kind,
                func.count().filter(j.status == "succeeded").label("succeeded"),
                func.count().filter(j.status == "failed").label("failed"),
                func.max(j.finished_at).label("last_finished_at"),
            )
            .where(j.finished_at >= since)
            .group_by(j.kind)
            .order_by(j.kind)
        )
    ).all()
    result: dict[str, Any] = {
        "queued": active.get("queued", 0),
        "retry": active.get("retry", 0),
        "running": active.get("running", 0),
        "oldest_due_age_s": round((now - oldest).total_seconds(), 1) if oldest else None,
        "last_24h": {
            "succeeded": finished.get("succeeded", 0),
            "failed": finished.get("failed", 0),
            "cancelled": finished.get("cancelled", 0),
        },
        "by_kind": [
            {
                "kind": row.kind,
                "succeeded": row.succeeded,
                "failed": row.failed,
                "last_finished_at": row.last_finished_at.isoformat()
                if row.last_finished_at
                else None,
            }
            for row in by_kind
        ],
        "recent_failures": None,
    }
    if include_errors:
        failures = (
            await session.scalars(
                select(j)
                .where(j.status == "failed")
                .order_by(j.finished_at.desc())
                .limit(RECENT_FAILURES)
            )
        ).all()
        result["recent_failures"] = [
            {
                "id": str(f.id),
                "kind": f.kind,
                "attempts": f.attempts,
                "finished_at": f.finished_at.isoformat() if f.finished_at else None,
                "last_error": (f.last_error or "")[:500] or None,
            }
            for f in failures
        ]
    return result
