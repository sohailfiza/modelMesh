"""Prompt templates, versions and labels (LLD §10). Every query is scoped to the caller's
organization and project; another tenant's ids are reported as not found.

Lifecycle: a version is created as a ``draft`` (editable), then ``published`` (immutable, DB
trigger), and may later be ``archived``. Labels point at published versions; moving a label is
how a release or a rollback happens, and every move is audited with the old and new version.
"""

from __future__ import annotations

import time
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit
from app.core.db_errors import is_unique_violation
from app.core.errors import ConflictError, InvalidRequestError, NotFoundError
from app.core.ids import uuid7
from app.core.time import utcnow
from app.database.models import Project, Prompt, PromptLabel, PromptVersion
from app.gateway.schemas import GatewayChatRequest
from app.gateway.service import ChatCompletionService, GatewayContext
from app.prompts.render import TemplateError, validate_template
from app.prompts.schemas import (
    EMPTY_SCHEMA,
    LabelOut,
    PromptCreate,
    PromptOut,
    PromptPatch,
    PromptTestIn,
    PromptTestOut,
    VersionCreate,
    VersionOut,
    VersionPatch,
)
from app.tenants.organizations import require_role
from app.tenants.principals import ApiKeyPrincipal, OrgAccess
from app.tenants.rbac import Role


def _check_template(template: list[dict[str, Any]], variables: dict[str, Any]) -> None:
    try:
        validate_template(template, variables)
    except TemplateError as exc:
        raise InvalidRequestError(str(exc), code="invalid_prompt_template") from exc


class PromptService:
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
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID, *, lock: bool = False
    ) -> Prompt:
        stmt = select(Prompt).where(
            Prompt.id == prompt_id,
            Prompt.organization_id == access.organization_id,
            Prompt.project_id == project_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Prompt not found.", code="prompt_not_found")
        return row

    async def get_version_row(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID, version: int
    ) -> PromptVersion:
        await self.get_row(access, project_id, prompt_id)
        row = await self.session.scalar(
            select(PromptVersion).where(
                PromptVersion.prompt_id == prompt_id,
                PromptVersion.organization_id == access.organization_id,
                PromptVersion.version == version,
            )
        )
        if row is None:
            raise NotFoundError("Prompt version not found.", code="prompt_not_found")
        return row

    async def _labels(self, prompt_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, int]]:
        if not prompt_ids:
            return {}
        rows = await self.session.execute(
            select(PromptLabel.prompt_id, PromptLabel.label, PromptVersion.version)
            .join(PromptVersion, PromptVersion.id == PromptLabel.prompt_version_id)
            .where(PromptLabel.prompt_id.in_(prompt_ids))
        )
        out: dict[uuid.UUID, dict[str, int]] = {}
        for pid, label, version in rows:
            out.setdefault(pid, {})[label] = version
        return out

    async def _out(self, row: Prompt) -> PromptOut:
        latest = await self.session.scalar(
            select(func.max(PromptVersion.version)).where(PromptVersion.prompt_id == row.id)
        )
        labels = await self._labels([row.id])
        return PromptOut.model_validate(row).model_copy(
            update={"latest_version": latest, "labels": labels.get(row.id, {})}
        )

    # --- prompts -------------------------------------------------------------------------

    async def create(
        self, access: OrgAccess, project_id: uuid.UUID, body: PromptCreate
    ) -> PromptOut:
        require_role(access, Role.DEVELOPER)
        await self._project(access, project_id)
        row = Prompt(
            id=uuid7(),
            organization_id=access.organization_id,
            project_id=project_id,
            name=body.name,
            description=body.description,
            tags=body.tags,
        )
        self.session.add(row)
        record_audit(
            self.session,
            actor=access.actor,
            action="prompt.create",
            organization_id=access.organization_id,
            target_type="prompt",
            target_id=row.id,
            changes={"name": body.name, "project_id": str(project_id)},
        )
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_prompts_project_id_name"):
                raise ConflictError(
                    "A prompt with this name already exists in the project.",
                    code="prompt_name_taken",
                ) from exc
            raise
        await self.session.refresh(row)
        return await self._out(row)

    async def list_prompts(
        self, access: OrgAccess, project_id: uuid.UUID, *, include_archived: bool = False
    ) -> list[PromptOut]:
        await self._project(access, project_id)
        latest = (
            select(PromptVersion.prompt_id, func.max(PromptVersion.version).label("latest"))
            .group_by(PromptVersion.prompt_id)
            .subquery()
        )
        stmt = (
            select(Prompt, latest.c.latest)
            .outerjoin(latest, latest.c.prompt_id == Prompt.id)
            .where(
                Prompt.organization_id == access.organization_id, Prompt.project_id == project_id
            )
            .order_by(Prompt.name)
        )
        if not include_archived:
            stmt = stmt.where(Prompt.archived_at.is_(None))
        rows = (await self.session.execute(stmt)).all()
        labels = await self._labels([p.id for p, _ in rows])
        return [
            PromptOut.model_validate(p).model_copy(
                update={"latest_version": v, "labels": labels.get(p.id, {})}
            )
            for p, v in rows
        ]

    async def get(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID
    ) -> PromptOut:
        return await self._out(await self.get_row(access, project_id, prompt_id))

    async def patch(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID, body: PromptPatch
    ) -> PromptOut:
        require_role(access, Role.DEVELOPER)
        row = await self.get_row(access, project_id, prompt_id, lock=True)
        changes: dict[str, Any] = {}
        if body.description is not None:
            row.description = body.description
            changes["description"] = body.description
        if body.tags is not None:
            row.tags = body.tags
            changes["tags"] = body.tags
        if body.archived is not None and body.archived != (row.archived_at is not None):
            row.archived_at = utcnow() if body.archived else None
            changes["archived"] = body.archived
        if changes:
            record_audit(
                self.session,
                actor=access.actor,
                action="prompt.update",
                organization_id=access.organization_id,
                target_type="prompt",
                target_id=row.id,
                changes=changes,
            )
            await self.session.commit()
            await self.session.refresh(row)
        return await self._out(row)

    # --- versions ------------------------------------------------------------------------

    async def create_version(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID, body: VersionCreate
    ) -> VersionOut:
        require_role(access, Role.DEVELOPER)
        template = [m.model_dump() for m in body.template]
        _check_template(template, body.variables)
        # Locking the prompt row serializes version numbering per prompt.
        await self.get_row(access, project_id, prompt_id, lock=True)
        latest = await self.session.scalar(
            select(func.max(PromptVersion.version)).where(PromptVersion.prompt_id == prompt_id)
        )
        row = PromptVersion(
            id=uuid7(),
            organization_id=access.organization_id,
            prompt_id=prompt_id,
            version=(latest or 0) + 1,
            template=template,
            variables=body.variables,
            default_model=body.default_model,
            default_params=body.default_params.model_dump(mode="json", exclude_none=True),
            changelog=body.changelog,
            created_by=access.principal.user_id,
        )
        self.session.add(row)
        record_audit(
            self.session,
            actor=access.actor,
            action="prompt.version_create",
            organization_id=access.organization_id,
            target_type="prompt",
            target_id=prompt_id,
            changes={"version": row.version},
        )
        await self.session.commit()
        await self.session.refresh(row)
        return VersionOut.model_validate(row)

    async def list_versions(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID
    ) -> list[VersionOut]:
        await self.get_row(access, project_id, prompt_id)
        rows = await self.session.scalars(
            select(PromptVersion)
            .where(PromptVersion.prompt_id == prompt_id)
            .order_by(PromptVersion.version.desc())
        )
        return [VersionOut.model_validate(r) for r in rows]

    async def get_version(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID, version: int
    ) -> VersionOut:
        return VersionOut.model_validate(
            await self.get_version_row(access, project_id, prompt_id, version)
        )

    async def update_draft(
        self,
        access: OrgAccess,
        project_id: uuid.UUID,
        prompt_id: uuid.UUID,
        version: int,
        body: VersionPatch,
    ) -> VersionOut:
        require_role(access, Role.DEVELOPER)
        row = await self.get_version_row(access, project_id, prompt_id, version)
        if row.status != "draft":
            raise ConflictError(
                f"Version {version} is {row.status} and cannot be edited; create a new version.",
                code="prompt_version_immutable",
            )
        template = [m.model_dump() for m in body.template] if body.template else row.template
        variables = body.variables if body.variables is not None else row.variables
        _check_template(template, variables or dict(EMPTY_SCHEMA))
        row.template = template
        row.variables = variables
        if body.default_model is not None:
            row.default_model = body.default_model
        if body.default_params is not None:
            row.default_params = body.default_params.model_dump(mode="json", exclude_none=True)
        if body.changelog is not None:
            row.changelog = body.changelog
        await self.session.commit()
        await self.session.refresh(row)
        return VersionOut.model_validate(row)

    async def publish(
        self,
        access: OrgAccess,
        project_id: uuid.UUID,
        prompt_id: uuid.UUID,
        version: int,
        label: str | None,
    ) -> VersionOut:
        require_role(access, Role.DEVELOPER)
        row = await self.get_version_row(access, project_id, prompt_id, version)
        if row.status != "draft":
            raise ConflictError(f"Version {version} is already {row.status}.", code="conflict")
        row.status = "published"
        row.published_at = utcnow()
        record_audit(
            self.session,
            actor=access.actor,
            action="prompt.version_publish",
            organization_id=access.organization_id,
            target_type="prompt",
            target_id=prompt_id,
            changes={"version": version},
        )
        await self.session.flush()
        if label is not None:
            await self._move_label(access, prompt_id, label, row)
        await self.session.commit()
        await self.session.refresh(row)
        return VersionOut.model_validate(row)

    async def archive_version(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID, version: int
    ) -> VersionOut:
        require_role(access, Role.DEVELOPER)
        row = await self.get_version_row(access, project_id, prompt_id, version)
        if row.status != "published":
            raise ConflictError(
                "Only published versions can be archived; a draft can simply be left unused.",
                code="conflict",
            )
        labelled = await self.session.scalar(
            select(PromptLabel.label).where(PromptLabel.prompt_version_id == row.id).limit(1)
        )
        if labelled is not None:
            raise ConflictError(
                f"Label '{labelled}' points at version {version}; move it first.",
                code="prompt_version_labelled",
            )
        row.status = "archived"
        record_audit(
            self.session,
            actor=access.actor,
            action="prompt.version_archive",
            organization_id=access.organization_id,
            target_type="prompt",
            target_id=prompt_id,
            changes={"version": version},
        )
        await self.session.commit()
        await self.session.refresh(row)
        return VersionOut.model_validate(row)

    # --- labels --------------------------------------------------------------------------

    async def _move_label(
        self, access: OrgAccess, prompt_id: uuid.UUID, label: str, target: PromptVersion
    ) -> LabelOut:
        if target.status != "published":
            raise ConflictError(
                f"Labels can only point at published versions; version {target.version} is "
                f"{target.status}.",
                code="prompt_version_not_published",
            )
        previous = await self.session.scalar(
            select(PromptVersion.version)
            .join(PromptLabel, PromptLabel.prompt_version_id == PromptVersion.id)
            .where(PromptLabel.prompt_id == prompt_id, PromptLabel.label == label)
        )
        now = utcnow()
        stmt = pg_insert(PromptLabel).values(
            prompt_id=prompt_id,
            label=label,
            organization_id=access.organization_id,
            prompt_version_id=target.id,
            updated_by=access.principal.user_id,
            updated_at=now,
        )
        await self.session.execute(
            stmt.on_conflict_do_update(
                index_elements=[PromptLabel.prompt_id, PromptLabel.label],
                set_={
                    "prompt_version_id": stmt.excluded.prompt_version_id,
                    "updated_by": stmt.excluded.updated_by,
                    "updated_at": stmt.excluded.updated_at,
                },
            )
        )
        record_audit(
            self.session,
            actor=access.actor,
            action="prompt.label_move",
            organization_id=access.organization_id,
            target_type="prompt",
            target_id=prompt_id,
            changes={"label": label, "from_version": previous, "to_version": target.version},
        )
        return LabelOut(
            label=label, version=target.version, prompt_version_id=target.id, updated_at=now
        )

    async def set_label(
        self,
        access: OrgAccess,
        project_id: uuid.UUID,
        prompt_id: uuid.UUID,
        label: str,
        version: int,
    ) -> LabelOut:
        require_role(access, Role.DEVELOPER)
        await self.get_row(access, project_id, prompt_id, lock=True)
        target = await self.get_version_row(access, project_id, prompt_id, version)
        out = await self._move_label(access, prompt_id, label, target)
        await self.session.commit()
        return out

    async def list_labels(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID
    ) -> list[LabelOut]:
        await self.get_row(access, project_id, prompt_id)
        rows = await self.session.execute(
            select(PromptLabel, PromptVersion.version)
            .join(PromptVersion, PromptVersion.id == PromptLabel.prompt_version_id)
            .where(PromptLabel.prompt_id == prompt_id)
            .order_by(PromptLabel.label)
        )
        return [
            LabelOut(
                label=lbl.label,
                version=v,
                prompt_version_id=lbl.prompt_version_id,
                updated_at=lbl.updated_at,
            )
            for lbl, v in rows
        ]

    async def delete_label(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_id: uuid.UUID, label: str
    ) -> None:
        require_role(access, Role.DEVELOPER)
        await self.get_row(access, project_id, prompt_id, lock=True)
        row = await self.session.get(PromptLabel, (prompt_id, label))
        if row is None:
            raise NotFoundError("Label not found.", code="prompt_not_found")
        await self.session.delete(row)
        record_audit(
            self.session,
            actor=access.actor,
            action="prompt.label_delete",
            organization_id=access.organization_id,
            target_type="prompt",
            target_id=prompt_id,
            changes={"label": label},
        )
        await self.session.commit()


async def run_prompt_test(
    service: PromptService,
    chat: ChatCompletionService,
    access: OrgAccess,
    project_id: uuid.UUID,
    prompt_id: uuid.UUID,
    version: int,
    body: PromptTestIn,
) -> PromptTestOut:
    """Render one version (drafts included) and run it once through the gateway service. The
    call is recorded as ``source = prompt_test``: routing, reliability, budgets and accounting
    apply; rate limits and the response cache do not."""
    require_role(access, Role.DEVELOPER)
    prompt = await service.get_row(access, project_id, prompt_id)
    row = await service.get_version_row(access, project_id, prompt_id, version)
    request = GatewayChatRequest.model_validate(
        {
            "model": body.model,
            "messages": [m.model_dump(mode="json", exclude_none=True) for m in body.messages],
            **body.params.model_dump(mode="json", exclude_none=True),
            "modelmesh": {
                "prompt": {"name": prompt.name, "version": version, "variables": body.variables},
                "metadata": {"prompt_test": True},
            },
        }
    )
    ctx = GatewayContext(
        principal=ApiKeyPrincipal.internal(access.organization_id, project_id),
        request_id=uuid7(),
        source="prompt_test",
    )
    started = time.monotonic()
    result = await chat.complete(request, ctx)
    data = result.body
    mm = data.get("modelmesh", {})
    choice = data["choices"][0]
    cost = mm.get("cost_usd")
    return PromptTestOut(
        request_id=ctx.request_id,
        prompt_version_id=row.id,
        model=data["model"],
        provider=mm.get("provider", ""),
        content=choice["message"]["content"] or "",
        finish_reason=choice.get("finish_reason"),
        usage=data.get("usage", {}),
        cost_usd=Decimal(cost) if cost is not None else None,
        latency_ms=int((time.monotonic() - started) * 1000),
    )
