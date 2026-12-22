"""Recalculate stored costs with a corrected price version (LLD §6.1).

Usage rows keep their token counts, so cost can be recomputed exactly. The first recalculation
of a row preserves its original cost in ``original_cost_usd``; later ones keep that first value.
``requests.cost_usd`` (the denormalized sum) is refreshed for every affected request, and one
audit entry records the aggregate delta. Runs synchronously and is bounded by ``MAX_ROWS``; the
job queue (Phase 6) will lift that bound.

Redis budget counters are not changed here: the next reconciliation pass (default every
5 minutes) resets them from the corrected usage rows.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import Actor, record_audit
from app.core.errors import InvalidRequestError, NotFoundError
from app.core.time import utcnow
from app.database.models import ModelPricing, RequestLog, UsageRecord

MAX_ROWS = 500_000
MAX_WINDOW = timedelta(days=400)


async def recalculate_costs(
    session: AsyncSession,
    actor: Actor,
    *,
    model_id: uuid.UUID,
    pricing_id: uuid.UUID,
    start: datetime,
    end: datetime,
) -> dict[str, Any]:
    if start >= end or end - start > MAX_WINDOW:
        raise InvalidRequestError(
            f"'from' must be before 'to' and the window at most {MAX_WINDOW.days} days.",
            code="invalid_range",
        )
    price = await session.get(ModelPricing, pricing_id)
    if price is None or price.model_id != model_id:
        raise NotFoundError("Pricing version not found for this model.", code="pricing_not_found")

    u = UsageRecord
    scope = [u.model_id == model_id, u.created_at >= start, u.created_at < end]
    count, old_total = (
        await session.execute(
            select(func.count(), func.coalesce(func.sum(u.cost_usd), 0)).where(*scope)
        )
    ).one()
    if count > MAX_ROWS:
        raise InvalidRequestError(
            f"{count} usage rows match; narrow the window to at most {MAX_ROWS} rows.",
            code="too_many_rows",
        )
    uncached = func.greatest(u.input_tokens - u.cached_input_tokens - u.cache_write_tokens, 0)
    new_cost = (
        uncached * price.input_per_mtok
        + u.cached_input_tokens * price.cached_input_per_mtok
        + u.cache_write_tokens * price.cache_write_per_mtok
        + u.output_tokens * price.output_per_mtok
    ) / Decimal(1_000_000)
    request_ids = (
        await session.scalars(
            update(u)
            .where(*scope)
            .values(
                original_cost_usd=func.coalesce(u.original_cost_usd, u.cost_usd),
                cost_usd=new_cost,
                pricing_id=pricing_id,
                recalculated_at=utcnow(),
            )
            .returning(u.request_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    ids = list(set(request_ids))
    for i in range(0, len(ids), 5000):
        chunk = ids[i : i + 5000]
        await session.execute(
            update(RequestLog)
            .where(RequestLog.id.in_(chunk))
            .values(
                cost_usd=select(func.sum(u.cost_usd))
                .where(u.request_id == RequestLog.id)
                .scalar_subquery()
            )
            .execution_options(synchronize_session=False)
        )
    new_total = Decimal(
        await session.scalar(select(func.coalesce(func.sum(u.cost_usd), 0)).where(*scope)) or 0
    )
    result = {
        "model_id": str(model_id),
        "pricing_id": str(pricing_id),
        "pricing_version": price.version,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "usage_rows": count,
        "requests": len(ids),
        "old_total_usd": str(Decimal(old_total)),
        "new_total_usd": str(new_total),
        "delta_usd": str(new_total - Decimal(old_total)),
    }
    record_audit(
        session,
        actor=actor,
        action="pricing.recalculated",
        organization_id=None,
        target_type="model",
        target_id=model_id,
        changes=result,
    )
    await session.commit()
    return result
