"""Cache purge (admin API). Audited."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit
from app.caching.schemas import CachePurgeIn, CachePurgeOut
from app.caching.service import ResponseCache
from app.core.errors import NotFoundError
from app.database.models import LLMModel, Project
from app.tenants.organizations import require_role
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role


class CacheAdminService:
    def __init__(self, session: AsyncSession, cache: ResponseCache) -> None:
        self.session = session
        self.cache = cache

    async def purge(self, access: OrgAccess, body: CachePurgeIn) -> CachePurgeOut:
        require_role(access, Role.ADMIN)
        org_id = access.organization_id
        if body.scope == "project":
            found = await self.session.scalar(
                select(Project.id).where(Project.id == body.id, Project.organization_id == org_id)
            )
            if found is None:
                raise NotFoundError("Project not found.")
            deleted = await self.cache.purge(org_id, project_id=body.id)
        elif body.scope == "model":
            if await self.session.scalar(select(LLMModel.id).where(LLMModel.id == body.id)) is None:
                raise NotFoundError("Model not found.")
            deleted = await self.cache.purge(org_id, model_id=body.id)
        else:
            deleted = await self.cache.purge(org_id)
        record_audit(
            self.session,
            actor=access.actor,
            action="cache.purge",
            organization_id=org_id,
            target_type=body.scope,
            target_id=body.id or org_id,
            changes={"semantic_rows_deleted": deleted},
        )
        await self.session.commit()
        return CachePurgeOut(scope=body.scope, id=body.id, semantic_rows_deleted=deleted)
