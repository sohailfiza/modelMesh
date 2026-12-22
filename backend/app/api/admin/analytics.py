"""Usage, cost and latency analytics plus the request log (organization members)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query

from app.api.deps import OrgAccessDep, SessionDep
from app.tenants.rbac import Role
from app.usage import analytics
from app.usage.analytics import Filters, GroupBy, Window
from app.usage.requests import get_request, list_requests

router = APIRouter(prefix="/orgs/{org_id}", tags=["admin: analytics"])

From = Annotated[datetime | None, Query(alias="from")]
To = Annotated[datetime | None, Query(alias="to")]


def _filters(
    access: OrgAccessDep,
    project_id: uuid.UUID | None,
    provider: str | None,
    model_id: uuid.UUID | None,
    api_key_id: uuid.UUID | None = None,
) -> Filters:
    return Filters(
        access.organization_id,
        project_id=project_id,
        api_key_id=api_key_id,
        provider=provider,
        model_id=model_id,
    )


@router.get("/analytics/overview")
async def analytics_overview(
    access: OrgAccessDep,
    session: SessionDep,
    start: From = None,
    end: To = None,
    project_id: uuid.UUID | None = None,
    provider: str | None = None,
    model_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    return await analytics.overview(
        session, _filters(access, project_id, provider, model_id), Window.parse(start, end)
    )


async def _series(
    access: OrgAccessDep,
    session: SessionDep,
    start: datetime | None,
    end: datetime | None,
    group_by: GroupBy,
    project_id: uuid.UUID | None,
    provider: str | None,
    model_id: uuid.UUID | None,
    api_key_id: uuid.UUID | None,
) -> dict[str, Any]:
    window = Window.parse(start, end)
    data = await analytics.usage_series(
        session, _filters(access, project_id, provider, model_id, api_key_id), window, group_by
    )
    return {"window": window.as_dict(), "group_by": group_by, "currency": "USD", "data": data}


@router.get("/analytics/usage")
async def analytics_usage(
    access: OrgAccessDep,
    session: SessionDep,
    start: From = None,
    end: To = None,
    group_by: GroupBy = "day",
    project_id: uuid.UUID | None = None,
    provider: str | None = None,
    model_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    return await _series(
        access, session, start, end, group_by, project_id, provider, model_id, api_key_id
    )


@router.get("/analytics/cost")
async def analytics_cost(
    access: OrgAccessDep,
    session: SessionDep,
    start: From = None,
    end: To = None,
    group_by: GroupBy = "day",
    project_id: uuid.UUID | None = None,
    provider: str | None = None,
    model_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Same aggregation as ``analytics/usage``; the cost fields are the point of interest
    (total cost, cost per successful request, share of estimated usage)."""
    return await _series(
        access, session, start, end, group_by, project_id, provider, model_id, api_key_id
    )


@router.get("/analytics/latency")
async def analytics_latency(
    access: OrgAccessDep,
    session: SessionDep,
    start: From = None,
    end: To = None,
    project_id: uuid.UUID | None = None,
    provider: str | None = None,
    model_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    window = Window.parse(start, end)
    data = await analytics.latency(
        session, _filters(access, project_id, provider, model_id), window
    )
    return {"window": window.as_dict(), "data": data}


@router.get("/requests")
async def requests_list(
    access: OrgAccessDep,
    session: SessionDep,
    start: From = None,
    end: To = None,
    project_id: uuid.UUID | None = None,
    provider: str | None = None,
    model_id: uuid.UUID | None = None,
    status: Literal["success", "error", "cancelled"] | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    return await list_requests(
        session,
        organization_id=access.organization_id,
        project_id=project_id,
        model_id=model_id,
        provider=provider,
        status=status,
        start=start,
        end=end,
        limit=limit,
        cursor=cursor,
    )


@router.get("/requests/{request_id}")
async def requests_get(
    request_id: uuid.UUID, access: OrgAccessDep, session: SessionDep
) -> dict[str, Any]:
    return await get_request(
        session,
        organization_id=access.organization_id,
        request_id=request_id,
        include_payload=access.role.at_least(Role.DEVELOPER),
    )
