from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.api.deps import OrgAccessDep, RedisDep, SessionDep, SettingsDep, require_org_role
from app.core.pagination import Page
from app.tenants.api_keys import ApiKeyService
from app.tenants.principals import OrgAccess
from app.tenants.projects import ProjectService
from app.tenants.rbac import Role
from app.tenants.schemas import (
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyOut,
    ProjectCreate,
    ProjectOut,
    ProjectUpdate,
)

router = APIRouter(prefix="/orgs/{org_id}/projects", tags=["admin: projects"])

Limit = Annotated[int, Query(ge=1, le=200)]
Admin = Annotated[OrgAccess, require_org_role(Role.ADMIN)]
Developer = Annotated[OrgAccess, require_org_role(Role.DEVELOPER)]


@router.get("", response_model=Page[ProjectOut])
async def list_projects(
    access: OrgAccessDep,
    session: SessionDep,
    limit: Limit = 50,
    cursor: str | None = None,
    include_archived: bool = False,
) -> Page[ProjectOut]:
    return await ProjectService(session).list(
        access, limit=limit, cursor=cursor, include_archived=include_archived
    )


@router.post("", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
async def create_project(body: ProjectCreate, access: Admin, session: SessionDep) -> ProjectOut:
    return ProjectOut.model_validate(await ProjectService(session).create(access, body))


@router.get("/{project_id}", response_model=ProjectOut)
async def get_project(
    project_id: uuid.UUID, access: OrgAccessDep, session: SessionDep
) -> ProjectOut:
    return ProjectOut.model_validate(await ProjectService(session).get(access, project_id))


@router.patch("/{project_id}", response_model=ProjectOut)
async def update_project(
    project_id: uuid.UUID, body: ProjectUpdate, access: Admin, session: SessionDep
) -> ProjectOut:
    return ProjectOut.model_validate(await ProjectService(session).update(access, project_id, body))


@router.post("/{project_id}/archive", response_model=ProjectOut)
async def archive_project(project_id: uuid.UUID, access: Admin, session: SessionDep) -> ProjectOut:
    return ProjectOut.model_validate(await ProjectService(session).archive(access, project_id))


@router.get("/{project_id}/api-keys", response_model=Page[ApiKeyOut])
async def list_api_keys(
    project_id: uuid.UUID,
    access: Developer,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    limit: Limit = 50,
    cursor: str | None = None,
) -> Page[ApiKeyOut]:
    return await ApiKeyService(session, redis, settings).list(
        access, project_id, limit=limit, cursor=cursor
    )


@router.post(
    "/{project_id}/api-keys", response_model=ApiKeyCreated, status_code=status.HTTP_201_CREATED
)
async def create_api_key(
    project_id: uuid.UUID,
    body: ApiKeyCreate,
    access: Developer,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> ApiKeyCreated:
    return await ApiKeyService(session, redis, settings).create(access, project_id, body)


@router.post("/{project_id}/api-keys/{key_id}/revoke", response_model=ApiKeyOut)
async def revoke_api_key(
    project_id: uuid.UUID,
    key_id: uuid.UUID,
    access: Developer,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> ApiKeyOut:
    return await ApiKeyService(session, redis, settings).revoke(access, project_id, key_id)
