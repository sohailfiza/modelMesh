"""Rate limits (organization scopes, platform global row) and budgets."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Response, status

from app.api.deps import OrgAccessDep, PlatformAdmin, SessionDep, require_org_role
from app.api.gateway.deps import GatewayDep
from app.budgets.schemas import BudgetCreate, BudgetOut, BudgetStatus, BudgetUpdate
from app.budgets.service import BudgetAdminService
from app.rate_limiting.admin import LimitAdminService
from app.rate_limiting.schemas import LimitOut, LimitsPut, LimitValuesIn
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role

router = APIRouter(prefix="/orgs/{org_id}", tags=["admin: limits and budgets"])
platform_router = APIRouter(prefix="/limits", tags=["admin: platform limits"])

Admin = Annotated[OrgAccess, require_org_role(Role.ADMIN)]


@router.get("/limits", response_model=list[LimitOut])
async def get_limits(access: OrgAccessDep, session: SessionDep) -> list[LimitOut]:
    rows = await LimitAdminService(session).list_org(access.organization_id)
    return [LimitOut.model_validate(r) for r in rows]


@router.put("/limits", response_model=list[LimitOut])
async def put_limits(
    body: LimitsPut, access: Admin, session: SessionDep, gateway: GatewayDep
) -> list[LimitOut]:
    rows = await LimitAdminService(session).put_org(access, body)
    gateway.admission.invalidate(access.organization_id)
    return [LimitOut.model_validate(r) for r in rows]


@platform_router.get("/global", response_model=LimitOut | None)
async def get_global_limits(admin: PlatformAdmin, session: SessionDep) -> LimitOut | None:
    row = await LimitAdminService(session).get_global()
    return LimitOut.model_validate(row) if row is not None else None


@platform_router.put("/global", response_model=LimitOut | None)
async def put_global_limits(
    body: LimitValuesIn, admin: PlatformAdmin, session: SessionDep, gateway: GatewayDep
) -> LimitOut | None:
    """All fields null removes the global limit row."""
    row = await LimitAdminService(session).put_global(admin.actor, body)
    gateway.admission.invalidate()
    return LimitOut.model_validate(row) if row is not None else None


@router.get("/budgets", response_model=list[BudgetOut])
async def list_budgets(access: OrgAccessDep, session: SessionDep) -> list[BudgetOut]:
    return [
        BudgetOut.model_validate(b)
        for b in await BudgetAdminService(session).list(access.organization_id)
    ]


@router.post("/budgets", response_model=BudgetOut, status_code=status.HTTP_201_CREATED)
async def create_budget(
    body: BudgetCreate, access: Admin, session: SessionDep, gateway: GatewayDep
) -> BudgetOut:
    row = await BudgetAdminService(session).create(access, body)
    gateway.admission.invalidate(access.organization_id)
    return BudgetOut.model_validate(row)


@router.get("/budgets/{budget_id}", response_model=BudgetOut)
async def get_budget(budget_id: uuid.UUID, access: OrgAccessDep, session: SessionDep) -> BudgetOut:
    return BudgetOut.model_validate(
        await BudgetAdminService(session).get(access.organization_id, budget_id)
    )


@router.patch("/budgets/{budget_id}", response_model=BudgetOut)
async def update_budget(
    budget_id: uuid.UUID,
    body: BudgetUpdate,
    access: Admin,
    session: SessionDep,
    gateway: GatewayDep,
) -> BudgetOut:
    row = await BudgetAdminService(session).update(access, budget_id, body)
    gateway.admission.invalidate(access.organization_id)
    return BudgetOut.model_validate(row)


@router.delete("/budgets/{budget_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_budget(
    budget_id: uuid.UUID, access: Admin, session: SessionDep, gateway: GatewayDep
) -> Response:
    await BudgetAdminService(session).delete(access, budget_id)
    gateway.admission.invalidate(access.organization_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/budgets/{budget_id}/status", response_model=BudgetStatus)
async def budget_status(
    budget_id: uuid.UUID, access: OrgAccessDep, session: SessionDep, gateway: GatewayDep
) -> BudgetStatus:
    return await BudgetAdminService(session).status(access, budget_id, gateway.admission.budgets)
