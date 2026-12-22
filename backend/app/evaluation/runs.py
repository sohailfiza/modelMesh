"""Evaluation runs: creation (validated, enqueued in the same transaction), status, results,
reports and cancellation."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit
from app.core.errors import AppError, ConflictError, InvalidRequestError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import Page, decode_cursor, encode_cursor
from app.database.models import (
    EvaluationCase,
    EvaluationResult,
    EvaluationRun,
    EvaluationRunTarget,
    Prompt,
    PromptLabel,
    PromptVersion,
)
from app.evaluation.datasets import DatasetService
from app.evaluation.metrics import MetricConfigError, get_metric
from app.evaluation.report import ResultRow, TargetInfo, build_report
from app.evaluation.schemas import (
    CaseInput,
    ResultOut,
    RunCreate,
    RunOut,
    TargetOut,
    TargetPrompt,
)
from app.gateway.schemas import GatewayChatRequest
from app.gateway.service import ChatCompletionService
from app.tenants.organizations import require_role
from app.tenants.principals import ApiKeyPrincipal, OrgAccess
from app.tenants.rbac import Role
from app.workers.queue import JobQueue

JOB_KIND = "evaluation.run"
FINAL = ("completed", "failed", "cancelled")


def job_dedupe_key(run_id: uuid.UUID) -> str:
    return f"eval-run:{run_id}"


def internal_principal(organization_id: uuid.UUID, project_id: uuid.UUID) -> ApiKeyPrincipal:
    return ApiKeyPrincipal.internal(organization_id, project_id)


def chat_body(
    model: str,
    messages: list[dict[str, Any]],
    params: dict[str, Any],
    metadata: dict[str, Any],
    prompt: dict[str, Any] | None = None,
) -> GatewayChatRequest:
    options: dict[str, Any] = {"metadata": metadata}
    if prompt is not None:
        options["prompt"] = prompt
    return GatewayChatRequest.model_validate(
        {"model": model, "messages": messages, **params, "modelmesh": options}
    )


async def load_result_rows(session: AsyncSession, run_id: uuid.UUID) -> list[ResultRow]:
    r = EvaluationResult
    rows = (
        await session.execute(
            select(
                r.target_id,
                r.case_id,
                r.repetition,
                r.error,
                r.latency_ms,
                r.input_tokens,
                r.output_tokens,
                r.cost_usd,
                r.output,
                r.scores,
            ).where(r.run_id == run_id)
        )
    ).all()
    return [
        ResultRow(
            target_id=x.target_id,
            case_id=x.case_id,
            repetition=x.repetition,
            ok=x.error is None,
            latency_ms=x.latency_ms,
            input_tokens=x.input_tokens,
            output_tokens=x.output_tokens,
            cost_usd=x.cost_usd,
            provider=(x.output or {}).get("provider"),
            usage_source=(x.output or {}).get("usage_source"),
            scores=x.scores or {},
        )
        for x in rows
    ]


async def compute_report(
    session: AsyncSession, run: EvaluationRun, *, stop_reason: str | None = None
) -> dict[str, Any]:
    targets = list(
        await session.scalars(
            select(EvaluationRunTarget)
            .where(EvaluationRunTarget.run_id == run.id)
            .order_by(EvaluationRunTarget.ordinal)
        )
    )
    n_cases = await session.scalar(
        select(func.count())
        .select_from(EvaluationCase)
        .where(EvaluationCase.dataset_version_id == run.dataset_version_id)
    )
    return build_report(
        status=run.status,
        targets=[TargetInfo(t.id, t.label, t.model) for t in targets],
        rows=await load_result_rows(session, run.id),
        metrics=[m["name"] for m in run.config["metrics"]],
        n_cases=int(n_cases or 0),
        repetitions=int(run.config["repetitions"]),
        stop_reason=stop_reason or (run.error or {}).get("message"),
    )


class RunService:
    def __init__(self, session: AsyncSession, chat: ChatCompletionService) -> None:
        self.session = session
        self.chat = chat

    async def _route_check(
        self,
        principal: ApiKeyPrincipal,
        model: str,
        messages: list[dict[str, Any]],
        params: dict[str, Any],
        param: str,
    ) -> None:
        try:
            body = chat_body(model, messages, params, {})
        except ValidationError as exc:
            raise InvalidRequestError(f"{param}: {exc.errors()[0]['msg']}", param=param) from exc
        try:
            await self.chat.dry_route(body, principal)
        except AppError as err:
            raise InvalidRequestError(
                f"{param}: {err.message}", code=err.code, param=param
            ) from err

    async def _target_prompt(
        self, access: OrgAccess, project_id: uuid.UUID, ref: TargetPrompt, param: str
    ) -> PromptVersion:
        """The exact version a target will render (a label is pinned now)."""
        stmt = (
            select(PromptVersion)
            .join(Prompt, Prompt.id == PromptVersion.prompt_id)
            .where(
                Prompt.organization_id == access.organization_id,
                Prompt.project_id == project_id,
                Prompt.name == ref.name,
            )
        )
        if ref.version is not None:
            stmt = stmt.where(PromptVersion.version == ref.version)
        else:
            stmt = stmt.join(PromptLabel, PromptLabel.prompt_version_id == PromptVersion.id).where(
                PromptLabel.label == (ref.label or "production")
            )
        found = await self.session.scalar(stmt)
        if found is None:
            which = (
                f"version {ref.version}" if ref.version else f"label '{ref.label or 'production'}'"
            )
            raise InvalidRequestError(
                f"{param}: prompt '{ref.name}' {which} not found.",
                code="prompt_not_found",
                param=param,
            )
        return found

    async def create(self, access: OrgAccess, project_id: uuid.UUID, body: RunCreate) -> RunOut:
        require_role(access, Role.DEVELOPER)
        datasets = DatasetService(self.session)
        version = await datasets.get_version(
            access, project_id, body.dataset_id, body.dataset_version
        )
        first = await self.session.scalar(
            select(EvaluationCase.input)
            .where(EvaluationCase.dataset_version_id == version.id)
            .order_by(EvaluationCase.ordinal)
            .limit(1)
        )
        sample = [
            m.model_dump(mode="json", exclude_none=True)
            for m in CaseInput.model_validate(first or {"prompt": "x"}).to_messages()
        ] or [{"role": "user", "content": "x"}]
        variables_only = await self.session.scalar(
            select(func.count())
            .select_from(EvaluationCase)
            .where(
                EvaluationCase.dataset_version_id == version.id,
                ~EvaluationCase.input.has_key("messages"),
                ~EvaluationCase.input.has_key("prompt"),
            )
        )
        principal = internal_principal(access.organization_id, project_id)
        metrics: list[dict[str, Any]] = []
        for i, m in enumerate(body.metrics):
            try:
                metric = get_metric(m.name)
                cfg = metric.parse_config(m.config)
            except MetricConfigError as exc:
                raise InvalidRequestError(str(exc), param=f"metrics[{i}]") from exc
            dumped = cfg.model_dump(mode="json", by_alias=True)
            if metric.name == "llm_judge":
                await self._route_check(
                    principal,
                    dumped["model"],
                    [{"role": "user", "content": "x"}],
                    {},
                    f"metrics[{i}].config.model",
                )
            metrics.append({"name": metric.name, "config": dumped})
        resolved: list[tuple[str, PromptVersion | None]] = []
        for i, t in enumerate(body.targets):
            pv = (
                await self._target_prompt(access, project_id, t.prompt, f"targets[{i}].prompt")
                if t.prompt is not None
                else None
            )
            model = t.model or (pv.default_model if pv is not None else None)
            if model is None:
                raise InvalidRequestError(
                    f"targets[{i}]: no model given and the prompt version has no default model.",
                    param=f"targets[{i}].model",
                )
            if pv is None and variables_only:
                raise InvalidRequestError(
                    f"targets[{i}]: {variables_only} case(s) contain only variables, which "
                    "needs a target with a prompt.",
                    param=f"targets[{i}].prompt",
                )
            await self._route_check(
                principal,
                model,
                sample,
                t.params.model_dump(mode="json", exclude_none=True),
                f"targets[{i}]",
            )
            resolved.append((model, pv))

        run = EvaluationRun(
            id=uuid7(),
            organization_id=access.organization_id,
            project_id=project_id,
            dataset_version_id=version.id,
            name=body.name,
            status="queued",
            config={
                "dataset": {"id": str(body.dataset_id), "version": version.version},
                "metrics": metrics,
                "repetitions": body.repetitions,
                "concurrency": body.concurrency,
                "max_cost_usd": str(body.max_cost_usd) if body.max_cost_usd else None,
            },
            total_pairs=version.case_count * len(body.targets) * body.repetitions,
            created_by=access.principal.user_id,
        )
        self.session.add(run)
        await self.session.flush()
        for i, (t, (model, pv)) in enumerate(zip(body.targets, resolved, strict=True)):
            self.session.add(
                EvaluationRunTarget(
                    id=uuid7(),
                    organization_id=access.organization_id,
                    run_id=run.id,
                    label=t.label,
                    ordinal=i,
                    model=model,
                    prompt_version_id=pv.id if pv is not None else None,
                    params=t.params.model_dump(mode="json", exclude_none=True),
                )
            )
        await JobQueue.enqueue(
            self.session,
            JOB_KIND,
            {"run_id": str(run.id)},
            organization_id=access.organization_id,
            max_attempts=3,
            dedupe_key=job_dedupe_key(run.id),
        )
        record_audit(
            self.session,
            actor=access.actor,
            action="evaluation_run.create",
            organization_id=access.organization_id,
            target_type="evaluation_run",
            target_id=run.id,
            changes={
                "name": body.name,
                "targets": [t.label for t in body.targets],
                "total_pairs": run.total_pairs,
            },
        )
        await self.session.commit()
        return await self.get(access, project_id, run.id)

    async def _row(
        self, access: OrgAccess, project_id: uuid.UUID, run_id: uuid.UUID
    ) -> EvaluationRun:
        run = await self.session.scalar(
            select(EvaluationRun).where(
                EvaluationRun.id == run_id,
                EvaluationRun.organization_id == access.organization_id,
                EvaluationRun.project_id == project_id,
            )
        )
        if run is None:
            raise NotFoundError("Evaluation run not found.")
        return run

    async def _out(self, run: EvaluationRun) -> RunOut:
        completed = await self.session.scalar(
            select(func.count())
            .select_from(EvaluationResult)
            .where(EvaluationResult.run_id == run.id)
        )
        targets = list(
            await self.session.scalars(
                select(EvaluationRunTarget)
                .where(EvaluationRunTarget.run_id == run.id)
                .order_by(EvaluationRunTarget.ordinal)
            )
        )
        out = RunOut.model_validate(run)
        out.completed_pairs = int(completed or 0)
        out.targets = [TargetOut.model_validate(t) for t in targets]
        return out

    async def get(self, access: OrgAccess, project_id: uuid.UUID, run_id: uuid.UUID) -> RunOut:
        return await self._out(await self._row(access, project_id, run_id))

    async def list(
        self, access: OrgAccess, project_id: uuid.UUID, *, limit: int, cursor: str | None
    ) -> Page[RunOut]:
        await DatasetService(self.session)._project(access, project_id)
        stmt = select(EvaluationRun).where(
            EvaluationRun.organization_id == access.organization_id,
            EvaluationRun.project_id == project_id,
        )
        after = decode_cursor(cursor)
        if after is not None:
            stmt = stmt.where(EvaluationRun.id < after)
        rows = list(
            await self.session.scalars(stmt.order_by(EvaluationRun.id.desc()).limit(limit + 1))
        )
        next_cursor = encode_cursor(rows[limit - 1].id) if len(rows) > limit else None
        return Page(data=[await self._out(r) for r in rows[:limit]], next_cursor=next_cursor)

    async def cancel(self, access: OrgAccess, project_id: uuid.UUID, run_id: uuid.UUID) -> RunOut:
        """Queued runs stop at once; running runs stop cooperatively within a few seconds,
        keeping the results written so far."""
        require_role(access, Role.DEVELOPER)
        run = await self._row(access, project_id, run_id)
        if run.status in FINAL:
            raise ConflictError(f"The run is already {run.status}.", code="run_finished")
        if run.status == "queued" and await JobQueue.cancel_by_dedupe(
            self.session, job_dedupe_key(run.id)
        ):
            await self.session.execute(
                update(EvaluationRun)
                .where(EvaluationRun.id == run.id)
                .values(
                    status="cancelled",
                    cancel_requested=True,
                    finished_at=func.now(),
                    error={"code": "cancelled", "message": "Cancelled before it started."},
                )
            )
        else:
            await self.session.execute(
                update(EvaluationRun)
                .where(EvaluationRun.id == run.id)
                .values(cancel_requested=True)
            )
        record_audit(
            self.session,
            actor=access.actor,
            action="evaluation_run.cancel",
            organization_id=access.organization_id,
            target_type="evaluation_run",
            target_id=run.id,
        )
        await self.session.commit()
        await self.session.refresh(run)
        return await self._out(run)

    async def results(
        self,
        access: OrgAccess,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        target_id: uuid.UUID | None,
        failed_only: bool,
        limit: int,
        cursor: str | None,
    ) -> Page[ResultOut]:
        await self._row(access, project_id, run_id)
        r = EvaluationResult
        stmt = select(r).where(r.run_id == run_id, r.organization_id == access.organization_id)
        if target_id is not None:
            stmt = stmt.where(r.target_id == target_id)
        if failed_only:
            stmt = stmt.where(r.error.is_not(None))
        after = decode_cursor(cursor)
        if after is not None:
            stmt = stmt.where(r.id > after)
        rows = list(await self.session.scalars(stmt.order_by(r.id).limit(limit + 1)))
        next_cursor = encode_cursor(rows[limit - 1].id) if len(rows) > limit else None
        return Page(
            data=[ResultOut.model_validate(x) for x in rows[:limit]], next_cursor=next_cursor
        )

    async def report(
        self, access: OrgAccess, project_id: uuid.UUID, run_id: uuid.UUID
    ) -> dict[str, Any]:
        run = await self._row(access, project_id, run_id)
        if run.status in FINAL and run.summary is not None:
            return run.summary
        return await compute_report(self.session, run)  # live, for a queued or running run
