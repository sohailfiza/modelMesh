"""Response cache administration."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter

from app.api.deps import SessionDep, require_org_role
from app.api.gateway.deps import GatewayDep
from app.caching.admin import CacheAdminService
from app.caching.schemas import CachePurgeIn, CachePurgeOut
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role

router = APIRouter(prefix="/orgs/{org_id}/cache", tags=["admin: cache"])

Admin = Annotated[OrgAccess, require_org_role(Role.ADMIN)]


@router.post("/purge", response_model=CachePurgeOut)
async def purge_cache(
    body: CachePurgeIn, access: Admin, session: SessionDep, gateway: GatewayDep
) -> CachePurgeOut:
    """Invalidate cached responses for the organization, one project, or one model."""
    return await CacheAdminService(session, gateway.cache).purge(access, body)
