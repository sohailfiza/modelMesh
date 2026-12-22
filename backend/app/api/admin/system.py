"""System health (any signed-in user) and the organization audit log (organization admins)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from app.api.deps import CurrentUser, SessionDep, require_org_role
from app.api.gateway.deps import GatewayDep
from app.api.ops import readiness
from app.audit.queries import list_audit_logs
from app.observability import system_health
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role

router = APIRouter(tags=["admin: system"])
Admin = Annotated[OrgAccess, require_org_role(Role.ADMIN)]


@router.get("/system/health")
async def health(
    request: Request, user: CurrentUser, session: SessionDep, gateway: GatewayDep
) -> dict[str, Any]:
    status, checks = await readiness(request.app.state)
    return {
        "status": status,
        "checks": checks,
        "models": await system_health.model_health(gateway),
        "jobs": await system_health.job_health(session, include_errors=user.is_platform_admin),
    }


@router.get("/orgs/{org_id}/audit-logs")
async def audit_logs(
    access: Admin,
    session: SessionDep,
    action: Annotated[str | None, Query(max_length=100)] = None,
    target_type: Annotated[str | None, Query(max_length=50)] = None,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    return await list_audit_logs(
        session,
        organization_id=access.organization_id,
        action=action,
        target_type=target_type,
        start=start,
        end=end,
        limit=limit,
        cursor=cursor,
    )
