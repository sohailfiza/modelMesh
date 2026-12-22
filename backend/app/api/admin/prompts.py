"""Prompt templates, versions, labels and test runs (API_DESIGN §5, Prompts)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Path, Response, status

from app.api.deps import OrgAccessDep, SessionDep, require_org_role
from app.api.gateway.deps import GatewayDep
from app.gateway.schemas import PromptLabel
from app.prompts.schemas import (
    LabelIn,
    LabelOut,
    PromptCreate,
    PromptOut,
    PromptPatch,
    PromptTestIn,
    PromptTestOut,
    PublishIn,
    VersionCreate,
    VersionOut,
    VersionPatch,
)
from app.prompts.service import PromptService, run_prompt_test
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role

router = APIRouter(prefix="/orgs/{org_id}/projects/{project_id}/prompts", tags=["admin: prompts"])
Developer = Annotated[OrgAccess, require_org_role(Role.DEVELOPER)]
LabelPath = Annotated[PromptLabel, Path()]


@router.get("", response_model=list[PromptOut])
async def list_prompts(
    project_id: uuid.UUID,
    access: OrgAccessDep,
    session: SessionDep,
    include_archived: bool = False,
) -> list[PromptOut]:
    return await PromptService(session).list_prompts(
        access, project_id, include_archived=include_archived
    )


@router.post("", response_model=PromptOut, status_code=status.HTTP_201_CREATED)
async def create_prompt(
    project_id: uuid.UUID, body: PromptCreate, access: Developer, session: SessionDep
) -> PromptOut:
    return await PromptService(session).create(access, project_id, body)


@router.get("/{prompt_id}", response_model=PromptOut)
async def get_prompt(
    project_id: uuid.UUID, prompt_id: uuid.UUID, access: OrgAccessDep, session: SessionDep
) -> PromptOut:
    return await PromptService(session).get(access, project_id, prompt_id)


@router.patch("/{prompt_id}", response_model=PromptOut)
async def patch_prompt(
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    body: PromptPatch,
    access: Developer,
    session: SessionDep,
) -> PromptOut:
    return await PromptService(session).patch(access, project_id, prompt_id, body)


# --- versions ---------------------------------------------------------------------------


@router.get("/{prompt_id}/versions", response_model=list[VersionOut])
async def list_versions(
    project_id: uuid.UUID, prompt_id: uuid.UUID, access: OrgAccessDep, session: SessionDep
) -> list[VersionOut]:
    return await PromptService(session).list_versions(access, project_id, prompt_id)


@router.post(
    "/{prompt_id}/versions", response_model=VersionOut, status_code=status.HTTP_201_CREATED
)
async def create_version(
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    body: VersionCreate,
    access: Developer,
    session: SessionDep,
) -> VersionOut:
    return await PromptService(session).create_version(access, project_id, prompt_id, body)


@router.get("/{prompt_id}/versions/{version}", response_model=VersionOut)
async def get_version(
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    version: int,
    access: OrgAccessDep,
    session: SessionDep,
) -> VersionOut:
    return await PromptService(session).get_version(access, project_id, prompt_id, version)


@router.patch("/{prompt_id}/versions/{version}", response_model=VersionOut)
async def update_draft(
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    version: int,
    body: VersionPatch,
    access: Developer,
    session: SessionDep,
) -> VersionOut:
    return await PromptService(session).update_draft(access, project_id, prompt_id, version, body)


@router.post("/{prompt_id}/versions/{version}/publish", response_model=VersionOut)
async def publish_version(
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    version: int,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
    body: PublishIn | None = None,
) -> VersionOut:
    out = await PromptService(session).publish(
        access, project_id, prompt_id, version, body.label if body else None
    )
    gateway.prompts.invalidate(project_id)
    return out


@router.post("/{prompt_id}/versions/{version}/archive", response_model=VersionOut)
async def archive_version(
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    version: int,
    access: Developer,
    session: SessionDep,
) -> VersionOut:
    return await PromptService(session).archive_version(access, project_id, prompt_id, version)


@router.post("/{prompt_id}/versions/{version}/test", response_model=PromptTestOut)
async def test_version(
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    version: int,
    body: PromptTestIn,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> PromptTestOut:
    """Run the version once (drafts included). Recorded as a request with
    ``source = prompt_test``; provider calls are billed like any other request."""
    return await run_prompt_test(
        PromptService(session), gateway.chat, access, project_id, prompt_id, version, body
    )


# --- labels -----------------------------------------------------------------------------


@router.get("/{prompt_id}/labels", response_model=list[LabelOut])
async def list_labels(
    project_id: uuid.UUID, prompt_id: uuid.UUID, access: OrgAccessDep, session: SessionDep
) -> list[LabelOut]:
    return await PromptService(session).list_labels(access, project_id, prompt_id)


@router.put("/{prompt_id}/labels/{label}", response_model=LabelOut)
async def set_label(
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    label: LabelPath,
    body: LabelIn,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> LabelOut:
    """Point a label at a published version. Rolling back is moving the label back."""
    out = await PromptService(session).set_label(access, project_id, prompt_id, label, body.version)
    gateway.prompts.invalidate(project_id)
    return out


@router.delete("/{prompt_id}/labels/{label}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_label(
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    label: LabelPath,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> Response:
    await PromptService(session).delete_label(access, project_id, prompt_id, label)
    gateway.prompts.invalidate(project_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
