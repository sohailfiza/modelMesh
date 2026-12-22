"""Opt-in prompt and response logging (spec §8: configurable logging with privacy controls).

Off by default. When ``settings.payload_logging.enabled`` is true on the project (or, if the
project does not set it, on the organization), the gateway stores the effective request (after
prompt rendering) and the response text in ``request_payloads``:

- secret-looking values (API keys, bearer tokens) and values under sensitive keys are replaced
  with ``[REDACTED]``; this is not a PII scrubber, and the docs say so;
- strings longer than ``MAX_STRING_CHARS`` are truncated with a marker;
- each row expires after ``retention_days`` (default 30) and is deleted by ``retention.purge``.

Stored payloads are returned only to developers and above in the request detail.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.database.models import Organization, Project
from app.observability.redaction import redact_obj

MAX_STRING_CHARS = 32_000
DEFAULT_RETENTION_DAYS = 30


class PayloadLoggingSettings(BaseModel):
    """Schema of ``settings.payload_logging`` (organization or project)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    retention_days: int = Field(default=DEFAULT_RETENTION_DAYS, ge=1, le=365)


@dataclass(frozen=True, slots=True)
class PayloadPolicy:
    enabled: bool = False
    retention_days: int = DEFAULT_RETENTION_DAYS


@dataclass(slots=True)
class PayloadRecord:
    request_body: dict[str, Any]
    response_body: dict[str, Any] | None
    expires_at: datetime


def _truncate(obj: Any) -> Any:
    if isinstance(obj, str):
        if len(obj) > MAX_STRING_CHARS:
            dropped = len(obj) - MAX_STRING_CHARS
            return obj[:MAX_STRING_CHARS] + f"…[truncated {dropped} chars]"
        return obj
    if isinstance(obj, dict):
        return {k: _truncate(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_truncate(v) for v in obj]
    return obj


def sanitize(obj: Any) -> Any:
    """Redact secrets (by key and by value pattern) and truncate long strings."""
    return _truncate(redact_obj(obj, 0, max_depth=32))


def build_record(
    policy: PayloadPolicy,
    request_body: dict[str, Any],
    *,
    content: str | None,
    finish_reason: str | None,
    status: Literal["success", "error", "cancelled"] | str,
) -> PayloadRecord:
    response: dict[str, Any] | None = None
    if content is not None:
        response = sanitize({"content": content, "finish_reason": finish_reason})
    elif status != "success":
        response = {"status": status}
    return PayloadRecord(
        request_body=sanitize(request_body),
        response_body=response,
        expires_at=utcnow() + timedelta(days=policy.retention_days),
    )


class PayloadPolicyStore:
    """Effective payload policy per (organization, project), cached for ``ttl_s``."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], ttl_s: float) -> None:
        self._sessionmaker = sessionmaker
        self._ttl = ttl_s
        self._cache: dict[tuple[uuid.UUID, uuid.UUID], tuple[float, PayloadPolicy]] = {}

    async def get(self, org_id: uuid.UUID, project_id: uuid.UUID) -> PayloadPolicy:
        key = (org_id, project_id)
        hit = self._cache.get(key)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
        async with self._sessionmaker() as session:
            org = await session.scalar(
                select(Organization.settings).where(Organization.id == org_id)
            )
            proj = await session.scalar(select(Project.settings).where(Project.id == project_id))
        raw = (proj or {}).get("payload_logging") or (org or {}).get("payload_logging")
        policy = PayloadPolicy()
        if raw:
            cfg = PayloadLoggingSettings.model_validate(raw)
            policy = PayloadPolicy(enabled=cfg.enabled, retention_days=cfg.retention_days)
        self._cache[key] = (time.monotonic() + self._ttl, policy)
        return policy

    def invalidate(self) -> None:
        self._cache.clear()
