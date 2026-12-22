"""Evaluation datasets and their immutable versions. Every query is scoped to the caller's
organization and project; another tenant's ids are reported as not found."""

from __future__ import annotations

import hashlib
import json
import uuid

from sqlalchemy import func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit
from app.core.db_errors import is_unique_violation
from app.core.errors import ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import Page
from app.database.models import (
    EvaluationCase,
    EvaluationDataset,
    EvaluationDatasetVersion,
    Project,
)
from app.evaluation.schemas import (
    CaseIn,
    CaseOut,
    DatasetCreate,
    DatasetDetail,
    DatasetOut,
    VersionCreate,
    VersionOut,
)
from app.tenants.organizations import require_role
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role

_INSERT_BATCH = 1000


def content_hash(cases: list[CaseIn]) -> bytes:
    canonical = json.dumps(
        [c.model_dump(mode="json", exclude_none=True) for c in cases],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).digest()


class DatasetService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _project(self, access: OrgAccess, project_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            select(Project.id).where(
                Project.id == project_id, Project.organization_id == access.organization_id
            )
        )
        if found is None:
            raise NotFoundError("Project not found.")

    async def get_row(
        self, access: OrgAccess, project_id: uuid.UUID, dataset_id: uuid.UUID
    ) -> EvaluationDataset:
        row = await self.session.scalar(
            select(EvaluationDataset).where(
                EvaluationDataset.id == dataset_id,
                EvaluationDataset.organization_id == access.organization_id,
                EvaluationDataset.project_id == project_id,
            )
        )
        if row is None:
            raise NotFoundError("Dataset not found.")
        return row

    async def get_version(
        self, access: OrgAccess, project_id: uuid.UUID, dataset_id: uuid.UUID, version: int | None
    ) -> EvaluationDatasetVersion:
        """A specific version, or the latest when ``version`` is None."""
        await self.get_row(access, project_id, dataset_id)
        stmt = select(EvaluationDatasetVersion).where(
            EvaluationDatasetVersion.dataset_id == dataset_id,
            EvaluationDatasetVersion.organization_id == access.organization_id,
        )
        if version is None:
            stmt = stmt.order_by(EvaluationDatasetVersion.version.desc()).limit(1)
        else:
            stmt = stmt.where(EvaluationDatasetVersion.version == version)
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError(
                "Dataset has no versions yet." if version is None else "Version not found."
            )
        return row

    async def create(
        self, access: OrgAccess, project_id: uuid.UUID, body: DatasetCreate
    ) -> DatasetOut:
        require_role(access, Role.DEVELOPER)
        await self._project(access, project_id)
        row = EvaluationDataset(
            id=uuid7(),
            organization_id=access.organization_id,
            project_id=project_id,
            name=body.name,
            description=body.description,
            task_type=body.task_type,
        )
        self.session.add(row)
        record_audit(
            self.session,
            actor=access.actor,
            action="evaluation_dataset.create",
            organization_id=access.organization_id,
            target_type="evaluation_dataset",
            target_id=row.id,
            changes={"name": body.name, "project_id": str(project_id)},
        )
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_evaluation_datasets_project_id_name"):
                raise ConflictError(
                    "A dataset with this name already exists in the project.",
                    code="dataset_name_taken",
                ) from exc
            raise
        await self.session.refresh(row)
        return DatasetOut.model_validate(row)

    async def list(self, access: OrgAccess, project_id: uuid.UUID) -> list[DatasetOut]:
        await self._project(access, project_id)
        latest = (
            select(
                EvaluationDatasetVersion.dataset_id,
                func.max(EvaluationDatasetVersion.version).label("latest"),
            )
            .group_by(EvaluationDatasetVersion.dataset_id)
            .subquery()
        )
        rows = (
            await self.session.execute(
                select(EvaluationDataset, latest.c.latest)
                .outerjoin(latest, latest.c.dataset_id == EvaluationDataset.id)
                .where(
                    EvaluationDataset.organization_id == access.organization_id,
                    EvaluationDataset.project_id == project_id,
                )
                .order_by(EvaluationDataset.name)
            )
        ).all()
        return [
            DatasetOut.model_validate(d).model_copy(update={"latest_version": v}) for d, v in rows
        ]

    async def detail(
        self, access: OrgAccess, project_id: uuid.UUID, dataset_id: uuid.UUID
    ) -> DatasetDetail:
        row = await self.get_row(access, project_id, dataset_id)
        versions = list(
            await self.session.scalars(
                select(EvaluationDatasetVersion)
                .where(EvaluationDatasetVersion.dataset_id == dataset_id)
                .order_by(EvaluationDatasetVersion.version.desc())
            )
        )
        out = DatasetDetail.model_validate(row)
        out.versions = [VersionOut.model_validate(v) for v in versions]
        out.latest_version = versions[0].version if versions else None
        return out

    async def create_version(
        self,
        access: OrgAccess,
        project_id: uuid.UUID,
        dataset_id: uuid.UUID,
        body: VersionCreate,
    ) -> VersionOut:
        """Write a new immutable version with all its cases in one transaction."""
        require_role(access, Role.DEVELOPER)
        await self.get_row(access, project_id, dataset_id)
        digest = content_hash(body.cases)
        previous = await self.session.scalar(
            select(EvaluationDatasetVersion)
            .where(EvaluationDatasetVersion.dataset_id == dataset_id)
            .order_by(EvaluationDatasetVersion.version.desc())
            .limit(1)
        )
        if previous is not None and previous.content_hash == digest:
            raise ConflictError(
                f"The cases are identical to version {previous.version}.",
                code="dataset_version_unchanged",
            )
        version = EvaluationDatasetVersion(
            id=uuid7(),
            organization_id=access.organization_id,
            dataset_id=dataset_id,
            version=(previous.version + 1) if previous else 1,
            case_count=len(body.cases),
            content_hash=digest,
            notes=body.notes,
            created_by=access.principal.user_id,
        )
        self.session.add(version)
        rows = [
            {
                "id": uuid7(),
                "organization_id": access.organization_id,
                "dataset_version_id": version.id,
                "ordinal": i,
                "external_id": c.external_id,
                "input": c.input.model_dump(mode="json", exclude_none=True),
                "reference": c.reference,
                "metadata": c.metadata,
            }
            for i, c in enumerate(body.cases)
        ]
        record_audit(
            self.session,
            actor=access.actor,
            action="evaluation_dataset.version_create",
            organization_id=access.organization_id,
            target_type="evaluation_dataset",
            target_id=dataset_id,
            changes={"version": version.version, "case_count": version.case_count},
        )
        try:
            # A concurrent writer of the same version number fails here, at the flush.
            await self.session.flush()  # the version row before its cases (no relationship)
            for start in range(0, len(rows), _INSERT_BATCH):
                await self.session.execute(
                    insert(EvaluationCase), rows[start : start + _INSERT_BATCH]
                )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_evaluation_dataset_versions_dataset_id_version"):
                raise ConflictError(
                    "Another version was created at the same time; retry.",
                    code="dataset_version_conflict",
                ) from exc
            raise
        await self.session.refresh(version)
        return VersionOut.model_validate(version)

    async def list_cases(
        self,
        access: OrgAccess,
        project_id: uuid.UUID,
        dataset_id: uuid.UUID,
        version: int,
        *,
        limit: int,
        cursor: str | None,
    ) -> Page[CaseOut]:
        v = await self.get_version(access, project_id, dataset_id, version)
        after = int(cursor) if cursor and cursor.isdigit() else -1
        rows = list(
            await self.session.scalars(
                select(EvaluationCase)
                .where(EvaluationCase.dataset_version_id == v.id, EvaluationCase.ordinal > after)
                .order_by(EvaluationCase.ordinal)
                .limit(limit + 1)
            )
        )
        next_cursor = str(rows[limit - 1].ordinal) if len(rows) > limit else None
        return Page(data=[CaseOut.model_validate(c) for c in rows[:limit]], next_cursor=next_cursor)
