"""Tenant-scoped database sessions: row-level security as defense in depth (ADR-0010).

Services filter by ``organization_id`` themselves; that remains the primary control and is what
the cross-tenant test suite checks. On top of it, once a request's organization is known its
session is *scoped*: every transaction then starts with

    SELECT set_config('role', 'modelmesh_tenant', true), set_config('modelmesh.org_id', :org, true)

so it runs as a role that the policies of migration 0008 restrict to that organization's rows. A
query that forgets its filter returns only the tenant's rows instead of everyone's, and a write
for another tenant fails. Both settings are transaction-local, so pooled connections never carry
them over.

Scoped today: organization-scoped admin requests, gateway request-log writes and semantic cache
reads and writes. Platform-admin requests, the worker's maintenance jobs and evaluation runs use
unscoped sessions (they span tenants or act as the platform) and rely on query filters.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, SessionTransaction

TENANT_ROLE = "modelmesh_tenant"
_INFO_KEY = "modelmesh_tenant_org"
_SCOPE_SQL = text(
    "SELECT set_config('role', :role, true), set_config('modelmesh.org_id', :org, true)"
)

_enabled = True


def configure(*, enabled: bool) -> None:
    """Turn scoping on or off for the process (``DATABASE_TENANT_RLS``)."""
    global _enabled
    _enabled = enabled


def is_enabled() -> bool:
    return _enabled


@event.listens_for(Session, "after_begin")
def _apply_scope(session: Session, transaction: SessionTransaction, connection: Connection) -> None:
    org = session.info.get(_INFO_KEY)
    if org is not None and _enabled and transaction.parent is None:
        connection.execute(_SCOPE_SQL, {"role": TENANT_ROLE, "org": org})


async def scope_session(session: AsyncSession, organization_id: uuid.UUID) -> None:
    """Scope ``session`` to one organization from now on (current and later transactions)."""
    if not _enabled:
        return
    org = str(organization_id)
    current = session.info.get(_INFO_KEY)
    if current is not None and current != org:
        raise RuntimeError("A session cannot be re-scoped to another organization.")
    session.info[_INFO_KEY] = org
    if session.in_transaction():
        await session.execute(_SCOPE_SQL, {"role": TENANT_ROLE, "org": org})


@asynccontextmanager
async def tenant_session(
    sessionmaker: async_sessionmaker[AsyncSession], organization_id: uuid.UUID, **kw: Any
) -> AsyncIterator[AsyncSession]:
    """A new session scoped to ``organization_id`` before its first statement."""
    async with sessionmaker(**kw) as session:
        if _enabled:
            session.info[_INFO_KEY] = str(organization_id)
        yield session
