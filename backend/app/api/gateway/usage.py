"""``GET /v1/usage``: aggregated usage for the calling key's project."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query

from app.api.deps import SessionDep, require_scope
from app.tenants.principals import ApiKeyPrincipal
from app.tenants.rbac import ApiKeyScope
from app.usage.analytics import Filters, Window, usage_series

router = APIRouter()


@router.get("/usage")
async def get_usage(
    session: SessionDep,
    principal: Annotated[ApiKeyPrincipal, require_scope(ApiKeyScope.USAGE_READ)],
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    group_by: Literal["day", "month", "model", "provider", "api_key"] = "day",
) -> dict[str, Any]:
    window = Window.parse(start, end)
    filters = Filters(principal.organization_id, project_id=principal.project_id)
    return {
        "object": "usage",
        "project_id": str(principal.project_id),
        "window": window.as_dict(),
        "group_by": group_by,
        "currency": "USD",
        "data": await usage_series(session, filters, window, group_by),
    }
