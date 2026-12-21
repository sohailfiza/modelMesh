"""Audit logging. Entries are added to the caller's session so they commit atomically with the
change they describe (DATABASE_DESIGN §5)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import AuditLog
from app.observability.redaction import redact_obj

ActorType = Literal["user", "api_key", "system"]


@dataclass(frozen=True, slots=True)
class RequestMeta:
    """Request facts worth recording with an audit entry."""

    request_id: str | None = None
    ip: str | None = None
    user_agent: str | None = None


@dataclass(frozen=True, slots=True)
class Actor:
    type: ActorType
    id: uuid.UUID | None
    meta: RequestMeta = RequestMeta()


SYSTEM_ACTOR = Actor(type="system", id=None)


def record_audit(
    session: AsyncSession,
    *,
    actor: Actor,
    action: str,
    organization_id: uuid.UUID | None,
    target_type: str | None = None,
    target_id: uuid.UUID | str | None = None,
    changes: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditLog(
            organization_id=organization_id,
            actor_type=actor.type,
            actor_id=actor.id,
            action=action,
            target_type=target_type,
            target_id=str(target_id) if target_id is not None else None,
            changes=redact_obj(changes, 0) if changes else None,
            ip=actor.meta.ip,
            user_agent=actor.meta.user_agent,
            request_id=actor.meta.request_id,
        )
    )
