"""Projects within an organization."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit
from app.core.db_errors import is_unique_violation
from app.core.errors import ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import Page, decode_cursor, encode_cursor
from app.core.time import utcnow
from app.database.models import Project
from app.tenants.organizations import require_role, validate_settings
from app.tenants.principals import OrgAccess
from app.tenants.rbac import Role
from app.tenants.schemas import ProjectCreate, ProjectOut, ProjectUpdate
from app.tenants.slugs import slugify


class ProjectService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, access: OrgAccess, project_id: uuid.UUID) -> Project:
        project = await self.session.scalar(
            select(Project).where(
                Project.id == project_id, Project.organization_id == access.organization_id
            )
        )
        if project is None:
            raise NotFoundError("Project not found.")
        return project

    async def list(
        self, access: OrgAccess, *, limit: int, cursor: str | None, include_archived: bool
    ) -> Page[ProjectOut]:
        stmt = select(Project).where(Project.organization_id == access.organization_id)
        if not include_archived:
            stmt = stmt.where(Project.archived_at.is_(None))
        after = decode_cursor(cursor)
        if after is not None:
            stmt = stmt.where(Project.id < after)
        rows = list(await self.session.scalars(stmt.order_by(Project.id.desc()).limit(limit + 1)))
        next_cursor = encode_cursor(rows[limit - 1].id) if len(rows) > limit else None
        return Page(
            data=[ProjectOut.model_validate(p) for p in rows[:limit]], next_cursor=next_cursor
        )

    async def create(self, access: OrgAccess, body: ProjectCreate) -> Project:
        require_role(access, Role.ADMIN)
        project = Project(
            id=uuid7(),
            organization_id=access.organization_id,
            name=body.name,
            slug=body.slug or slugify(body.name),
            settings=validate_settings(body.settings),
        )
        self.session.add(project)
        record_audit(
            self.session,
            actor=access.actor,
            action="project.create",
            organization_id=access.organization_id,
            target_type="project",
            target_id=project.id,
            changes={"name": project.name, "slug": project.slug},
        )
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_projects_organization_id_slug"):
                raise ConflictError(
                    "A project with this slug already exists.", code="slug_taken", param="slug"
                ) from exc
            raise
        await self.session.refresh(project)
        return project

    async def update(
        self, access: OrgAccess, project_id: uuid.UUID, patch: ProjectUpdate
    ) -> Project:
        require_role(access, Role.ADMIN)
        project = await self.get(access, project_id)
        changes: dict[str, object] = {}
        if patch.name is not None and patch.name != project.name:
            changes["name"] = {"from": project.name, "to": patch.name}
            project.name = patch.name
        if patch.settings is not None:
            new = validate_settings(patch.settings)
            changes["settings"] = {"from": project.settings, "to": new}
            project.settings = new
        if changes:
            record_audit(
                self.session,
                actor=access.actor,
                action="project.update",
                organization_id=access.organization_id,
                target_type="project",
                target_id=project.id,
                changes=changes,
            )
            await self.session.commit()
            await self.session.refresh(project)
        return project

    async def archive(self, access: OrgAccess, project_id: uuid.UUID) -> Project:
        """Archive a project. Its keys stop authenticating within the auth-cache TTL."""
        require_role(access, Role.ADMIN)
        project = await self.get(access, project_id)
        if project.archived_at is None:
            project.archived_at = utcnow()
            record_audit(
                self.session,
                actor=access.actor,
                action="project.archive",
                organization_id=access.organization_id,
                target_type="project",
                target_id=project.id,
            )
            await self.session.commit()
            await self.session.refresh(project)
        return project
