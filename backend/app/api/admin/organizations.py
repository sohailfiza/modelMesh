from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Response, status

from app.api.deps import CurrentUser, OrgAccessDep, SessionDep, require_org_role
from app.tenants.organizations import OrganizationService
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role
from app.tenants.schemas import (
    MemberAdd,
    MemberOut,
    MemberUpdate,
    OrganizationCreate,
    OrganizationOut,
    OrganizationUpdate,
    OrganizationWithRole,
)

router = APIRouter(prefix="/orgs", tags=["admin: organizations"])


@router.get("", response_model=list[OrganizationWithRole])
async def list_organizations(
    user: CurrentUser,
    session: SessionDep,
    all_orgs: Annotated[bool, Query(alias="all", description="Platform admins only")] = False,
) -> list[OrganizationWithRole]:
    service = OrganizationService(session)
    rows = await (service.list_all(user) if all_orgs else service.list_for_user(user))
    return [
        OrganizationWithRole.model_validate(
            {**OrganizationOut.model_validate(r.organization).model_dump(), "role": r.role}
        )
        for r in rows
    ]


@router.post("", response_model=OrganizationOut, status_code=status.HTTP_201_CREATED)
async def create_organization(
    body: OrganizationCreate, user: CurrentUser, session: SessionDep
) -> OrganizationOut:
    org = await OrganizationService(session).create(user, body.name, body.slug)
    await session.refresh(org)
    return OrganizationOut.model_validate(org)


@router.get("/{org_id}", response_model=OrganizationOut)
async def get_organization(access: OrgAccessDep, session: SessionDep) -> OrganizationOut:
    return OrganizationOut.model_validate(await OrganizationService(session).get(access))


@router.patch("/{org_id}", response_model=OrganizationOut)
async def update_organization(
    body: OrganizationUpdate,
    access: Annotated[OrgAccess, require_org_role(Role.ADMIN)],
    session: SessionDep,
) -> OrganizationOut:
    org = await OrganizationService(session).update(access, body)
    await session.refresh(org)
    return OrganizationOut.model_validate(org)


@router.delete("/{org_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_organization(
    access: Annotated[OrgAccess, require_org_role(Role.OWNER)], session: SessionDep
) -> Response:
    await OrganizationService(session).soft_delete(access)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{org_id}/members", response_model=list[MemberOut])
async def list_members(access: OrgAccessDep, session: SessionDep) -> list[MemberOut]:
    return await OrganizationService(session).list_members(access)


@router.post("/{org_id}/members", response_model=MemberOut, status_code=status.HTTP_201_CREATED)
async def add_member(
    body: MemberAdd,
    access: Annotated[OrgAccess, require_org_role(Role.ADMIN)],
    session: SessionDep,
) -> MemberOut:
    return await OrganizationService(session).add_member(access, body.email, body.role)


@router.patch("/{org_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def update_member(
    user_id: uuid.UUID,
    body: MemberUpdate,
    access: Annotated[OrgAccess, require_org_role(Role.ADMIN)],
    session: SessionDep,
) -> Response:
    await OrganizationService(session).update_member(access, user_id, body.role)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{org_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(user_id: uuid.UUID, access: OrgAccessDep, session: SessionDep) -> Response:
    await OrganizationService(session).remove_member(access, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
