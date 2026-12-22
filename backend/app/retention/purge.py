"""Retention: the recurring ``retention.purge`` job (DATABASE_DESIGN §6).

Nothing is deleted unless it was configured:

- ``request_payloads`` rows are deleted after their ``expires_at``. Payloads are only written when
  payload logging is enabled, and the expiry comes from its ``retention_days`` (default 30).
- ``requests`` older than the organization's ``settings.retention_days`` are deleted, and with
  them (by ``ON DELETE CASCADE``) their attempts, usage records, payloads, experiment assignments
  and feedback. Unset (the default) keeps them indefinitely. The minimum is 31 days, so the
  current monthly budget period can always be reconciled from usage records.
- ``audit_logs`` of an organization older than ``settings.audit_retention_days`` (minimum 90)
  are deleted. Platform-level audit rows (no organization) are kept.

Deletes run in batches so one run never holds long locks, and each run is bounded; a backlog is
worked off over several runs. Every organization purge that deletes rows is itself audited.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.dml import Delete

from app.audit.service import SYSTEM_ACTOR, record_audit
from app.core.time import utcnow
from app.database.models import AuditLog, Organization, RequestLog, RequestPayload
from app.observability.logging import get_logger
from app.observability.metrics import RETENTION_ROWS_DELETED

log = get_logger("modelmesh.retention")


@dataclass
class PurgeResult:
    payloads: int = 0
    requests: dict[uuid.UUID, int] = field(default_factory=dict)
    audit_logs: dict[uuid.UUID, int] = field(default_factory=dict)


async def _delete_batches(
    sessionmaker: async_sessionmaker[AsyncSession],
    build: Callable[[int], Delete],
    *,
    batch: int,
    max_batches: int,
) -> int:
    total = 0
    for _ in range(max_batches):
        async with sessionmaker() as session:
            stmt = build(batch)
            result = await session.execute(stmt)
            await session.commit()
        deleted = int(result.rowcount or 0)  # type: ignore[attr-defined]
        total += deleted
        if deleted < batch:
            break
    return total


def _int_setting(settings: dict[str, object], key: str) -> int | None:
    value = settings.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def purge(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    batch: int = 5000,
    max_batches: int = 20,
) -> PurgeResult:
    now = now or utcnow()
    result = PurgeResult()

    def payloads(limit: int) -> Delete:
        ids = (
            select(RequestPayload.request_id)
            .where(RequestPayload.expires_at <= now)
            .limit(limit)
            .scalar_subquery()
        )
        return delete(RequestPayload).where(RequestPayload.request_id.in_(ids))

    result.payloads = await _delete_batches(
        sessionmaker, payloads, batch=batch, max_batches=max_batches
    )
    RETENTION_ROWS_DELETED.labels(table="request_payloads").inc(result.payloads)

    async with sessionmaker() as session:
        orgs = (await session.execute(select(Organization.id, Organization.settings))).all()

    for org_id, settings in orgs:
        settings = settings or {}
        request_days = _int_setting(settings, "retention_days")
        audit_days = _int_setting(settings, "audit_retention_days")
        changes: dict[str, object] = {}
        if request_days is not None:
            cutoff = now - timedelta(days=request_days)

            def requests(limit: int, org: uuid.UUID = org_id, before: datetime = cutoff) -> Delete:
                ids = (
                    select(RequestLog.id)
                    .where(RequestLog.organization_id == org, RequestLog.created_at < before)
                    .limit(limit)
                    .scalar_subquery()
                )
                return delete(RequestLog).where(RequestLog.id.in_(ids))

            n = await _delete_batches(sessionmaker, requests, batch=batch, max_batches=max_batches)
            if n:
                result.requests[org_id] = n
                changes["requests"] = {"deleted": n, "created_before": cutoff.isoformat()}
                RETENTION_ROWS_DELETED.labels(table="requests").inc(n)
        if audit_days is not None:
            cutoff = now - timedelta(days=audit_days)

            def audits(limit: int, org: uuid.UUID = org_id, before: datetime = cutoff) -> Delete:
                ids = (
                    select(AuditLog.id)
                    .where(AuditLog.organization_id == org, AuditLog.created_at < before)
                    .limit(limit)
                    .scalar_subquery()
                )
                return delete(AuditLog).where(AuditLog.id.in_(ids))

            n = await _delete_batches(sessionmaker, audits, batch=batch, max_batches=max_batches)
            if n:
                result.audit_logs[org_id] = n
                changes["audit_logs"] = {"deleted": n, "created_before": cutoff.isoformat()}
                RETENTION_ROWS_DELETED.labels(table="audit_logs").inc(n)
        if changes:
            async with sessionmaker() as session:
                record_audit(
                    session,
                    actor=SYSTEM_ACTOR,
                    action="retention.purge",
                    organization_id=org_id,
                    target_type="organization",
                    target_id=org_id,
                    changes=changes,
                )
                await session.commit()
            log.info(
                "retention_purged",
                organization_id=str(org_id),
                **{k: v["deleted"] for k, v in changes.items() if isinstance(v, dict)},
            )
    return result
