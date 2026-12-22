"""User feedback on gateway requests (``POST /v1/feedback``), the quality signal experiments can
use for live traffic (HLD gap 8). One feedback per request; a later submission replaces it."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.core.time import utcnow
from app.database.models import RequestFeedback, RequestLog
from app.tenants.principals import ApiKeyPrincipal


class FeedbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: uuid.UUID
    score: Annotated[float, Field(ge=0, le=1)] | None = None
    label: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    comment: Annotated[str, Field(max_length=2048)] | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> FeedbackIn:
        if self.score is None and self.label is None:
            raise ValueError("give a score, a label or both")
        return self


class FeedbackOut(BaseModel):
    object: str = "feedback"
    request_id: uuid.UUID
    score: Decimal | None
    label: str | None
    comment: str | None
    updated_at: datetime


async def submit_feedback(
    session: AsyncSession, principal: ApiKeyPrincipal, body: FeedbackIn
) -> FeedbackOut:
    """Requests of other projects are reported as not found, like requests that do not exist."""
    owned = await session.scalar(
        select(RequestLog.id).where(
            RequestLog.id == body.request_id,
            RequestLog.organization_id == principal.organization_id,
            RequestLog.project_id == principal.project_id,
        )
    )
    if owned is None:
        raise NotFoundError("Request not found.", param="request_id")
    now = utcnow()
    score = Decimal(str(round(body.score, 3))) if body.score is not None else None
    stmt = pg_insert(RequestFeedback).values(
        request_id=body.request_id,
        organization_id=principal.organization_id,
        project_id=principal.project_id,
        score=score,
        label=body.label,
        comment=body.comment,
        updated_at=now,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[RequestFeedback.request_id],
            set_={
                "score": stmt.excluded.score,
                "label": stmt.excluded.label,
                "comment": stmt.excluded.comment,
                "updated_at": stmt.excluded.updated_at,
            },
        )
    )
    await session.commit()
    return FeedbackOut(
        request_id=body.request_id,
        score=score,
        label=body.label,
        comment=body.comment,
        updated_at=now,
    )
