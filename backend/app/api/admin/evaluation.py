"""Evaluation datasets, runs, results and reports (API_DESIGN §5, Evaluation)."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query, status

from app.api.deps import OrgAccessDep, SessionDep, require_org_role
from app.api.gateway.deps import GatewayDep
from app.core.pagination import Page
from app.evaluation.datasets import DatasetService
from app.evaluation.metrics import REGISTRY
from app.evaluation.runs import RunService
from app.evaluation.schemas import (
    CaseOut,
    DatasetCreate,
    DatasetDetail,
    DatasetOut,
    ResultOut,
    RunCreate,
    RunOut,
    VersionCreate,
    VersionOut,
)
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role

router = APIRouter(prefix="/orgs/{org_id}", tags=["admin: evaluation"])
project = "/projects/{project_id}"

Limit = Annotated[int, Query(ge=1, le=200)]
Developer = Annotated[OrgAccess, require_org_role(Role.DEVELOPER)]


@router.get("/metrics")
async def list_metrics(access: OrgAccessDep) -> list[dict[str, Any]]:
    """Available evaluation metrics and the JSON Schema of each one's config."""
    return [m.schema() for m in sorted(REGISTRY.values(), key=lambda m: m.name)]


# --- datasets -----------------------------------------------------------------------------


@router.get(f"{project}/datasets", response_model=list[DatasetOut])
async def list_datasets(
    project_id: uuid.UUID, access: OrgAccessDep, session: SessionDep
) -> list[DatasetOut]:
    return await DatasetService(session).list(access, project_id)


@router.post(f"{project}/datasets", response_model=DatasetOut, status_code=status.HTTP_201_CREATED)
async def create_dataset(
    project_id: uuid.UUID, body: DatasetCreate, access: Developer, session: SessionDep
) -> DatasetOut:
    return await DatasetService(session).create(access, project_id, body)


@router.get(f"{project}/datasets/{{dataset_id}}", response_model=DatasetDetail)
async def get_dataset(
    project_id: uuid.UUID, dataset_id: uuid.UUID, access: OrgAccessDep, session: SessionDep
) -> DatasetDetail:
    return await DatasetService(session).detail(access, project_id, dataset_id)


@router.post(
    f"{project}/datasets/{{dataset_id}}/versions",
    response_model=VersionOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_dataset_version(
    project_id: uuid.UUID,
    dataset_id: uuid.UUID,
    body: VersionCreate,
    access: Developer,
    session: SessionDep,
) -> VersionOut:
    """A new immutable version holding exactly these cases."""
    return await DatasetService(session).create_version(access, project_id, dataset_id, body)


@router.get(
    f"{project}/datasets/{{dataset_id}}/versions/{{version}}/cases", response_model=Page[CaseOut]
)
async def list_cases(
    project_id: uuid.UUID,
    dataset_id: uuid.UUID,
    version: int,
    access: OrgAccessDep,
    session: SessionDep,
    limit: Limit = 50,
    cursor: str | None = None,
) -> Page[CaseOut]:
    return await DatasetService(session).list_cases(
        access, project_id, dataset_id, version, limit=limit, cursor=cursor
    )


# --- runs ---------------------------------------------------------------------------------


@router.get(f"{project}/eval-runs", response_model=Page[RunOut])
async def list_runs(
    project_id: uuid.UUID,
    access: OrgAccessDep,
    session: SessionDep,
    gateway: GatewayDep,
    limit: Limit = 50,
    cursor: str | None = None,
) -> Page[RunOut]:
    return await RunService(session, gateway.chat).list(
        access, project_id, limit=limit, cursor=cursor
    )


@router.post(f"{project}/eval-runs", response_model=RunOut, status_code=status.HTTP_201_CREATED)
async def create_run(
    project_id: uuid.UUID,
    body: RunCreate,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> RunOut:
    """Validate and enqueue a run. A worker (``python -m app.cli worker``) executes it."""
    return await RunService(session, gateway.chat).create(access, project_id, body)


@router.get(f"{project}/eval-runs/{{run_id}}", response_model=RunOut)
async def get_run(
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    access: OrgAccessDep,
    session: SessionDep,
    gateway: GatewayDep,
) -> RunOut:
    return await RunService(session, gateway.chat).get(access, project_id, run_id)


@router.post(f"{project}/eval-runs/{{run_id}}/cancel", response_model=RunOut)
async def cancel_run(
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    access: Developer,
    session: SessionDep,
    gateway: GatewayDep,
) -> RunOut:
    return await RunService(session, gateway.chat).cancel(access, project_id, run_id)


@router.get(f"{project}/eval-runs/{{run_id}}/results", response_model=Page[ResultOut])
async def list_results(
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    access: OrgAccessDep,
    session: SessionDep,
    gateway: GatewayDep,
    target_id: uuid.UUID | None = None,
    failed_only: bool = False,
    limit: Limit = 50,
    cursor: str | None = None,
) -> Page[ResultOut]:
    return await RunService(session, gateway.chat).results(
        access,
        project_id,
        run_id,
        target_id=target_id,
        failed_only=failed_only,
        limit=limit,
        cursor=cursor,
    )


@router.get(f"{project}/eval-runs/{{run_id}}/report")
async def get_report(
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    access: OrgAccessDep,
    session: SessionDep,
    gateway: GatewayDep,
) -> dict[str, Any]:
    """Aggregates with confidence intervals, pairwise comparisons and limitations. Stored when
    the run finishes; computed from the results so far while it is queued or running."""
    return await RunService(session, gateway.chat).report(access, project_id, run_id)
