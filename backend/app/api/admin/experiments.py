"""A/B experiments on live gateway traffic (API_DESIGN §5, Experiments)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, status

from app.api.deps import OrgAccessDep, SessionDep, require_org_role
from app.api.gateway.deps import GatewayDep
from app.experiments.schemas import (
    ExperimentCreate,
    ExperimentOut,
    ExperimentPatch,
    ExperimentResults,
)
from app.experiments.service import ExperimentService
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role

router = APIRouter(
    prefix="/orgs/{org_id}/projects/{project_id}/experiments", tags=["admin: experiments"]
)
Developer = Annotated[OrgAccess, require_org_role(Role.DEVELOPER)]


@router.get("", response_model=list[ExperimentOut])
async def list_experiments(
    project_id: uuid.UUID, access: OrgAccessDep, session: SessionDep, gateway: GatewayDep
) -> list[ExperimentOut]:
    return await ExperimentService(session, gateway.chat).list_experiments(access, project_id)


@router.post("", response_model=ExperimentOut, status_code=status.HTTP_201_CREATED)
async def create_experiment(
    project_id: uuid.UUID,
    body: ExperimentCreate,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> ExperimentOut:
    """Create a draft. The first variant is the control. Nothing is assigned until started."""
    return await ExperimentService(session, gateway.chat).create(access, project_id, body)


@router.get("/{experiment_id}", response_model=ExperimentOut)
async def get_experiment(
    project_id: uuid.UUID,
    experiment_id: uuid.UUID,
    access: OrgAccessDep,
    session: SessionDep,
    gateway: GatewayDep,
) -> ExperimentOut:
    return await ExperimentService(session, gateway.chat).get(access, project_id, experiment_id)


@router.patch("/{experiment_id}", response_model=ExperimentOut)
async def patch_experiment(
    project_id: uuid.UUID,
    experiment_id: uuid.UUID,
    body: ExperimentPatch,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> ExperimentOut:
    out = await ExperimentService(session, gateway.chat).patch(
        access, project_id, experiment_id, body
    )
    gateway.experiments.invalidate(access.organization_id)
    return out


@router.post("/{experiment_id}/start", response_model=ExperimentOut)
async def start_experiment(
    project_id: uuid.UUID,
    experiment_id: uuid.UUID,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> ExperimentOut:
    out = await ExperimentService(session, gateway.chat).start(access, project_id, experiment_id)
    gateway.experiments.invalidate(access.organization_id)
    return out


@router.post("/{experiment_id}/pause", response_model=ExperimentOut)
async def pause_experiment(
    project_id: uuid.UUID,
    experiment_id: uuid.UUID,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> ExperimentOut:
    out = await ExperimentService(session, gateway.chat).pause(access, project_id, experiment_id)
    gateway.experiments.invalidate(access.organization_id)
    return out


@router.post("/{experiment_id}/complete", response_model=ExperimentOut)
async def complete_experiment(
    project_id: uuid.UUID,
    experiment_id: uuid.UUID,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> ExperimentOut:
    """Stop assigning traffic and store the final analysis."""
    out = await ExperimentService(session, gateway.chat).complete(access, project_id, experiment_id)
    gateway.experiments.invalidate(access.organization_id)
    return out


@router.get("/{experiment_id}/results", response_model=ExperimentResults)
async def experiment_results(
    project_id: uuid.UUID,
    experiment_id: uuid.UUID,
    access: OrgAccessDep,
    session: SessionDep,
    gateway: GatewayDep,
) -> ExperimentResults:
    """Per-variant metrics, comparisons with the control and the verdict. Interim (computed on
    request) until the experiment is completed, then the stored final analysis."""
    return await ExperimentService(session, gateway.chat).results(access, project_id, experiment_id)
