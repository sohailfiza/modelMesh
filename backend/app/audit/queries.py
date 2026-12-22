"""Read side of the audit log for the admin API (tenant-scoped, newest first)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import decode_cursor, encode_cursor
from app.database.models import AuditLog, User


async def list_audit_logs(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    action: str | None = None,
    target_type: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """``action`` matches a prefix (``prompt.`` lists every prompt action). ``changes`` is
    returned as stored: it was redacted when the entry was written."""
    a = AuditLog
    stmt = (
        select(a, User.email)
        .outerjoin(User, (a.actor_type == "user") & (User.id == a.actor_id))
        .where(a.organization_id == organization_id)
    )
    if action:
        escaped = action.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(a.action.like(f"{escaped}%", escape="\\"))
    if target_type:
        stmt = stmt.where(a.target_type == target_type)
    if start is not None:
        stmt = stmt.where(a.created_at >= start)
    if end is not None:
        stmt = stmt.where(a.created_at < end)
    after = decode_cursor(cursor)
    if after is not None:
        stmt = stmt.where(a.id < after)  # UUIDv7: id order = creation order
    rows = (await session.execute(stmt.order_by(a.id.desc()).limit(limit + 1))).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "data": [
            {
                "id": str(row.AuditLog.id),
                "created_at": row.AuditLog.created_at.isoformat(),
                "actor_type": row.AuditLog.actor_type,
                "actor_id": str(row.AuditLog.actor_id) if row.AuditLog.actor_id else None,
                "actor_email": row.email,
                "action": row.AuditLog.action,
                "target_type": row.AuditLog.target_type,
                "target_id": row.AuditLog.target_id,
                "changes": row.AuditLog.changes,
                "request_id": row.AuditLog.request_id,
            }
            for row in rows
        ],
        "next_cursor": encode_cursor(rows[-1].AuditLog.id) if more and rows else None,
    }
