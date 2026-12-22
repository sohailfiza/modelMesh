"""Experiment configuration and lifecycle (LLD §11).

``draft`` → ``running`` ⇄ ``paused`` → ``completed``. Variants are fixed once an experiment
has started: changing weights or targets mid-flight would mix two experiments in one result.
Completing stores the final analysis; until then results are computed on request and marked
interim.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import SYSTEM_ACTOR, Actor, record_audit
from app.core.db_errors import is_unique_violation
from app.core.errors import AppError, ConflictError, InvalidRequestError, NotFoundError
from app.core.ids import uuid7
from app.core.time import utcnow
from app.database.models import (
    Experiment,
    ExperimentVariant,
    Project,
    Prompt,
    PromptVersion,
)
from app.experiments.analysis import VariantInfo, analyze, load_samples
from app.experiments.schemas import (
    ExperimentCreate,
    ExperimentOut,
    ExperimentPatch,
    ExperimentResults,
    VariantIn,
    VariantOut,
)
from app.gateway.schemas import GatewayChatRequest
from app.gateway.service import ChatCompletionService
from app.tenants.organizations import require_role
from app.tenants.principals import ApiKeyPrincipal, OrgAccess
from app.tenants.rbac import Role

_ACTIONS = {
    "running": "experiment.start",
    "paused": "experiment.pause",
    "completed": "experiment.complete",
}


class ExperimentService:
    def __init__(self, session: AsyncSession, chat: ChatCompletionService) -> None:
        self.session = session
        self.chat = chat

    # --- lookups ---------------------------------------------------------------------------

    async def _project(self, access: OrgAccess, project_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            select(Project.id).where(
                Project.id == project_id, Project.organization_id == access.organization_id
            )
        )
        if found is None:
            raise NotFoundError("Project not found.")

    async def get_row(
        self,
        access: OrgAccess,
        project_id: uuid.UUID,
        experiment_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> Experiment:
        stmt = select(Experiment).where(
            Experiment.id == experiment_id,
            Experiment.organization_id == access.organization_id,
            Experiment.project_id == project_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Experiment not found.")
        return row

    async def _variants(
        self, experiment_id: uuid.UUID
    ) -> list[tuple[ExperimentVariant, int | None]]:
        rows = await self.session.execute(
            select(ExperimentVariant, PromptVersion.version)
            .outerjoin(PromptVersion, PromptVersion.id == ExperimentVariant.prompt_version_id)
            .where(ExperimentVariant.experiment_id == experiment_id)
            .order_by(ExperimentVariant.ordinal)
        )
        return [(v, n) for v, n in rows]

    async def _out(self, row: Experiment) -> ExperimentOut:
        variants = await self._variants(row.id)
        return ExperimentOut(
            id=row.id,
            project_id=row.project_id,
            name=row.name,
            hypothesis=row.hypothesis,
            status=row.status,
            assignment_unit=row.assignment_unit,
            match={"model": row.match_model, "prompt": row.match_prompt},
            primary_metric=row.primary_metric,
            min_samples_per_variant=row.min_samples_per_variant,
            alpha=float(row.alpha),
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            started_at=row.started_at,
            completed_at=row.completed_at,
            variants=[
                VariantOut(
                    id=v.id,
                    name=v.name,
                    ordinal=v.ordinal,
                    weight=v.weight,
                    model=v.model,
                    prompt_version_id=v.prompt_version_id,
                    prompt_version=n,
                )
                for v, n in variants
            ],
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    # --- validation ------------------------------------------------------------------------

    async def _prompt_versions(
        self, access: OrgAccess, project_id: uuid.UUID, prompt_name: str | None
    ) -> dict[int, PromptVersion]:
        if prompt_name is None:
            return {}
        prompt_id = await self.session.scalar(
            select(Prompt.id).where(
                Prompt.organization_id == access.organization_id,
                Prompt.project_id == project_id,
                Prompt.name == prompt_name,
            )
        )
        if prompt_id is None:
            raise InvalidRequestError(
                f"Prompt '{prompt_name}' does not exist in this project.",
                code="prompt_not_found",
                param="match.prompt",
            )
        rows = await self.session.scalars(
            select(PromptVersion).where(PromptVersion.prompt_id == prompt_id)
        )
        return {v.version: v for v in rows}

    async def _route_check(self, principal: ApiKeyPrincipal, model: str, param: str) -> None:
        body = GatewayChatRequest.model_validate(
            {"model": model, "messages": [{"role": "user", "content": "x"}]}
        )
        try:
            await self.chat.dry_route(body, principal)
        except AppError as err:
            raise InvalidRequestError(
                f"{param}: {err.message}", code=err.code, param=param
            ) from err

    async def _build_variants(
        self,
        access: OrgAccess,
        project_id: uuid.UUID,
        experiment_id: uuid.UUID,
        variants: list[VariantIn],
        match_prompt: str | None,
        *,
        require_published: bool,
    ) -> list[ExperimentVariant]:
        versions = await self._prompt_versions(access, project_id, match_prompt)
        principal = ApiKeyPrincipal.internal(access.organization_id, project_id)
        out: list[ExperimentVariant] = []
        for i, v in enumerate(variants):
            version_id: uuid.UUID | None = None
            if v.prompt_version is not None:
                if match_prompt is None:
                    raise InvalidRequestError(
                        "A variant with prompt_version needs match.prompt.",
                        param=f"variants[{i}].prompt_version",
                    )
                pv = versions.get(v.prompt_version)
                if pv is None:
                    raise InvalidRequestError(
                        f"Prompt '{match_prompt}' has no version {v.prompt_version}.",
                        code="prompt_not_found",
                        param=f"variants[{i}].prompt_version",
                    )
                if require_published and pv.status != "published":
                    raise InvalidRequestError(
                        f"Prompt '{match_prompt}' version {pv.version} is {pv.status}; "
                        "experiments serve live traffic and need published versions.",
                        code="prompt_version_not_published",
                        param=f"variants[{i}].prompt_version",
                    )
                version_id = pv.id
            if v.model is not None:
                await self._route_check(principal, v.model, f"variants[{i}].model")
            out.append(
                ExperimentVariant(
                    id=uuid7(),
                    organization_id=access.organization_id,
                    experiment_id=experiment_id,
                    name=v.name,
                    ordinal=i,
                    weight=v.weight,
                    model=v.model,
                    prompt_version_id=version_id,
                )
            )
        return out

    async def _revalidate(self, access: OrgAccess, row: Experiment) -> None:
        """Before (re)starting: prompt versions must be published and variant models routable
        under the current policies, which may have changed since the experiment was created."""
        variants = await self._variants(row.id)
        as_input = [
            VariantIn(name=v.name, weight=v.weight, model=v.model, prompt_version=n)
            for v, n in variants
        ]
        await self._build_variants(
            access, row.project_id, row.id, as_input, row.match_prompt, require_published=True
        )

    # --- CRUD ------------------------------------------------------------------------------

    async def create(
        self, access: OrgAccess, project_id: uuid.UUID, body: ExperimentCreate
    ) -> ExperimentOut:
        require_role(access, Role.DEVELOPER)
        await self._project(access, project_id)
        row = Experiment(
            id=uuid7(),
            organization_id=access.organization_id,
            project_id=project_id,
            name=body.name,
            hypothesis=body.hypothesis,
            status="draft",
            assignment_unit=body.assignment_unit,
            match_model=body.match.model,
            match_prompt=body.match.prompt,
            match_key=body.match.key,
            primary_metric=body.primary_metric,
            min_samples_per_variant=body.min_samples_per_variant,
            alpha=body.alpha,
            starts_at=body.starts_at,
            ends_at=body.ends_at,
            created_by=access.principal.user_id,
        )
        variants = await self._build_variants(
            access, project_id, row.id, body.variants, body.match.prompt, require_published=False
        )
        self.session.add(row)
        record_audit(
            self.session,
            actor=access.actor,
            action="experiment.create",
            organization_id=access.organization_id,
            target_type="experiment",
            target_id=row.id,
            changes={"name": body.name, "match": body.match.key, "variants": len(variants)},
        )
        try:
            await self.session.flush()  # the experiment before its variants (no relationship)
            self.session.add_all(variants)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_experiments_project_id_name"):
                raise ConflictError(
                    "An experiment with this name already exists in the project.",
                    code="experiment_name_taken",
                ) from exc
            raise
        await self.session.refresh(row)
        return await self._out(row)

    async def list_experiments(
        self, access: OrgAccess, project_id: uuid.UUID
    ) -> list[ExperimentOut]:
        await self._project(access, project_id)
        rows = await self.session.scalars(
            select(Experiment)
            .where(
                Experiment.organization_id == access.organization_id,
                Experiment.project_id == project_id,
            )
            .order_by(Experiment.created_at.desc())
        )
        return [await self._out(r) for r in rows]

    async def get(
        self, access: OrgAccess, project_id: uuid.UUID, experiment_id: uuid.UUID
    ) -> ExperimentOut:
        return await self._out(await self.get_row(access, project_id, experiment_id))

    async def patch(
        self,
        access: OrgAccess,
        project_id: uuid.UUID,
        experiment_id: uuid.UUID,
        body: ExperimentPatch,
    ) -> ExperimentOut:
        require_role(access, Role.DEVELOPER)
        row = await self.get_row(access, project_id, experiment_id, lock=True)
        if row.status not in ("draft", "paused"):
            raise ConflictError(
                f"A {row.status} experiment cannot be edited; pause it first.",
                code="experiment_state_conflict",
            )
        for name, value in body.model_dump(exclude_none=True, exclude={"variants"}).items():
            setattr(row, name, value)
        changes = body.model_dump(exclude_none=True, exclude={"variants"}, mode="json")
        starts, ends = row.starts_at, row.ends_at
        if starts and ends and ends <= starts:
            raise InvalidRequestError("ends_at must be after starts_at.", param="ends_at")
        if body.variants is not None:
            if row.status != "draft":
                raise ConflictError(
                    "Variants cannot change after the experiment has started.",
                    code="experiment_state_conflict",
                )
            variants = await self._build_variants(
                access,
                project_id,
                row.id,
                body.variants,
                row.match_prompt,
                require_published=False,
            )
            await self.session.execute(
                delete(ExperimentVariant).where(ExperimentVariant.experiment_id == row.id)
            )
            self.session.add_all(variants)
            changes["variants"] = len(variants)
        if changes:
            record_audit(
                self.session,
                actor=access.actor,
                action="experiment.update",
                organization_id=access.organization_id,
                target_type="experiment",
                target_id=row.id,
                changes=changes,
            )
        await self.session.commit()
        await self.session.refresh(row)
        return await self._out(row)

    # --- lifecycle -------------------------------------------------------------------------

    async def _transition(
        self, actor: Actor, row: Experiment, status: str, changes: dict[str, Any]
    ) -> None:
        previous = row.status
        row.status = status
        record_audit(
            self.session,
            actor=actor,
            action=_ACTIONS[status],
            organization_id=row.organization_id,
            target_type="experiment",
            target_id=row.id,
            changes={"from": previous, "to": status, **changes},
        )

    async def start(
        self, access: OrgAccess, project_id: uuid.UUID, experiment_id: uuid.UUID
    ) -> ExperimentOut:
        require_role(access, Role.DEVELOPER)
        row = await self.get_row(access, project_id, experiment_id, lock=True)
        if row.status not in ("draft", "paused"):
            raise ConflictError(
                f"A {row.status} experiment cannot be started.", code="experiment_state_conflict"
            )
        if row.ends_at is not None and row.ends_at <= utcnow():
            raise ConflictError(
                "ends_at is in the past; move it before starting.",
                code="experiment_state_conflict",
            )
        await self._revalidate(access, row)
        if row.started_at is None:
            row.started_at = utcnow()
        await self._transition(access.actor, row, "running", {})
        match_key = row.match_key  # read before commit: a rollback expires the row
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if is_unique_violation(exc, "uq_experiments_running_match"):
                raise ConflictError(
                    "Another running experiment already targets the same traffic "
                    f"({match_key}); pause or complete it first.",
                    code="experiment_conflict",
                ) from exc
            raise
        await self.session.refresh(row)
        return await self._out(row)

    async def pause(
        self, access: OrgAccess, project_id: uuid.UUID, experiment_id: uuid.UUID
    ) -> ExperimentOut:
        require_role(access, Role.DEVELOPER)
        row = await self.get_row(access, project_id, experiment_id, lock=True)
        if row.status != "running":
            raise ConflictError(
                f"A {row.status} experiment cannot be paused.", code="experiment_state_conflict"
            )
        await self._transition(access.actor, row, "paused", {})
        await self.session.commit()
        await self.session.refresh(row)
        return await self._out(row)

    async def complete(
        self, access: OrgAccess, project_id: uuid.UUID, experiment_id: uuid.UUID
    ) -> ExperimentOut:
        require_role(access, Role.DEVELOPER)
        row = await self.get_row(access, project_id, experiment_id, lock=True)
        if row.status not in ("running", "paused"):
            raise ConflictError(
                f"A {row.status} experiment cannot be completed.",
                code="experiment_state_conflict",
            )
        await self.finalize(row, access.actor)
        await self.session.commit()
        await self.session.refresh(row)
        return await self._out(row)

    async def finalize(self, row: Experiment, actor: Actor) -> None:
        """Store the final analysis and mark the experiment completed (caller commits)."""
        row.result = await self.compute(row, running=False)
        row.completed_at = utcnow()
        await self._transition(actor, row, "completed", {"status": row.result["status"]})

    async def compute(self, row: Experiment, *, running: bool) -> dict[str, Any]:
        variants = [
            VariantInfo(v.id, v.name, v.ordinal, v.weight, v.model, v.prompt_version_id)
            for v, _ in await self._variants(row.id)
        ]
        samples, truncated = await load_samples(self.session, row.id)
        return analyze(
            variants,
            samples,
            primary_metric=row.primary_metric,
            min_samples=row.min_samples_per_variant,
            alpha=float(row.alpha),
            truncated=truncated,
            running=running,
        )

    async def results(
        self, access: OrgAccess, project_id: uuid.UUID, experiment_id: uuid.UUID
    ) -> ExperimentResults:
        row = await self.get_row(access, project_id, experiment_id)
        if row.status == "completed" and row.result is not None:
            return ExperimentResults(
                experiment_id=row.id, status=row.status, final=True, result=row.result
            )
        result = await self.compute(row, running=row.status == "running")
        return ExperimentResults(
            experiment_id=row.id, status=row.status, final=False, result=result
        )


async def complete_expired(session: AsyncSession, chat: ChatCompletionService) -> int:
    """Complete running experiments whose ``ends_at`` has passed (recurring worker job)."""
    rows = (
        await session.scalars(
            select(Experiment)
            .where(Experiment.status == "running", Experiment.ends_at <= utcnow())
            .with_for_update(skip_locked=True)
        )
    ).all()
    service = ExperimentService(session, chat)
    for row in rows:
        await service.finalize(row, SYSTEM_ACTOR)
    await session.commit()
    return len(rows)
