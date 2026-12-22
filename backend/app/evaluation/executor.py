"""Evaluation run execution: the ``evaluation.run`` job handler (LLD §12.1).

Dataset version -> (case x target x repetition) pairs -> bounded-concurrency execution through
the gateway's completion service (routing, reliability, budgets, accounting; no rate limits,
no response cache) -> scoring -> one result row per pair -> report.

Resumable: results are unique per pair and only missing pairs run, so a retried job (worker
crash, lost lease) continues where it stopped. Stops early, keeping what was written, when the
run is cancelled, its cost cap is reached, or a hard budget refuses the run's calls.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.caching.embeddings import EmbeddingProvider
from app.core.errors import AppError
from app.core.ids import uuid7
from app.database.models import (
    EvaluationCase,
    EvaluationResult,
    EvaluationRun,
    EvaluationRunTarget,
    Prompt,
    PromptVersion,
)
from app.evaluation.metrics import (
    JudgeCall,
    Metric,
    MetricScore,
    MetricServices,
    ScoringInput,
    get_metric,
)
from app.evaluation.runs import chat_body, compute_report, internal_principal
from app.evaluation.schemas import CaseInput
from app.gateway.service import ChatCompletionService, GatewayContext
from app.observability.logging import get_logger
from app.observability.metrics import EVAL_RESULTS
from app.providers.schemas import ChatMessage
from app.workers.queue import ClaimedJob
from app.workers.worker import PermanentJobError

log = get_logger("modelmesh.evaluation")

CANCEL_POLL_S = 2.0
MAX_ERROR_MESSAGE = 500
JUDGE_MAX_TOKENS = 400


@dataclass(slots=True)
class _Pair:
    case: EvaluationCase
    messages: list[ChatMessage]
    target: EvaluationRunTarget
    repetition: int
    variables: dict[str, Any] | None = None


class _Stop:
    def __init__(self) -> None:
        self.reason: str | None = None
        self.code: str | None = None

    def set(self, code: str, reason: str) -> None:
        if self.code is None:
            self.code, self.reason = code, reason


def _decimal(value: Any) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


class EvaluationExecutor:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        chat: ChatCompletionService,
        embedder: EmbeddingProvider | None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._chat = chat
        self._embedder = embedder

    async def handle(self, job: ClaimedJob) -> None:
        try:
            run_id = uuid.UUID(str(job.payload["run_id"]))
        except (KeyError, ValueError) as exc:
            raise PermanentJobError(f"invalid payload: {exc}") from exc
        try:
            await self.execute(run_id)
        except Exception as exc:
            if job.attempts >= job.max_attempts:  # last attempt: don't leave the run 'running'
                await self._mark_failed(run_id, f"{type(exc).__name__}: {exc}")
            raise

    async def _mark_failed(self, run_id: uuid.UUID, message: str) -> None:
        async with self._sessionmaker() as session:
            await session.execute(
                update(EvaluationRun)
                .where(EvaluationRun.id == run_id, EvaluationRun.status.in_(("queued", "running")))
                .values(
                    status="failed",
                    finished_at=func.now(),
                    error={"code": "internal_error", "message": message[:MAX_ERROR_MESSAGE]},
                )
            )
            await session.commit()

    async def execute(self, run_id: uuid.UUID) -> None:
        async with self._sessionmaker() as session:
            run = await session.get(EvaluationRun, run_id)
            if run is None:
                raise PermanentJobError(f"evaluation run {run_id} not found")
            if run.status in ("completed", "failed", "cancelled"):
                return
            targets = list(
                await session.scalars(
                    select(EvaluationRunTarget)
                    .where(EvaluationRunTarget.run_id == run.id)
                    .order_by(EvaluationRunTarget.ordinal)
                )
            )
            cases = list(
                await session.scalars(
                    select(EvaluationCase)
                    .where(EvaluationCase.dataset_version_id == run.dataset_version_id)
                    .order_by(EvaluationCase.ordinal)
                )
            )
            done = {
                (t, c, r)
                for t, c, r in (
                    await session.execute(
                        select(
                            EvaluationResult.target_id,
                            EvaluationResult.case_id,
                            EvaluationResult.repetition,
                        ).where(EvaluationResult.run_id == run.id)
                    )
                ).all()
            }
            # Prompt targets render by (name, version), resolved once here.
            prompt_refs = {
                pv_id: {"name": name, "version": number}
                for pv_id, name, number in (
                    await session.execute(
                        select(PromptVersion.id, Prompt.name, PromptVersion.version)
                        .join(Prompt, Prompt.id == PromptVersion.prompt_id)
                        .where(
                            PromptVersion.id.in_(
                                [t.prompt_version_id for t in targets if t.prompt_version_id]
                            )
                        )
                    )
                ).all()
            }
            spent = await self._spent(session, run.id)
            run.status = "running"
            run.started_at = run.started_at or func.now()
            await session.commit()
            org_id, project_id, config = run.organization_id, run.project_id, run.config
            cancel_requested = run.cancel_requested

        stop = _Stop()
        if cancel_requested:
            stop.set("cancelled", "Cancelled by a user.")
        metrics = [(get_metric(m["name"]), m["config"]) for m in config["metrics"]]
        parsed = [(metric, metric.parse_config(cfg)) for metric, cfg in metrics]
        cap = _decimal(config.get("max_cost_usd"))
        services = MetricServices(embedder=self._embedder)
        state = {"spent": spent}
        principal = internal_principal(org_id, project_id)

        async def judge(model: str, messages: list[dict[str, Any]]) -> JudgeCall:
            body = chat_body(
                model,
                messages,
                {"temperature": 0, "max_tokens": JUDGE_MAX_TOKENS},
                {"evaluation_run_id": str(run_id), "evaluation_role": "judge"},
            )
            resp = await self._chat.complete(
                body, GatewayContext(principal, uuid7(), source="evaluation")
            )
            mm = resp.body["modelmesh"]
            cost = _decimal(mm.get("cost_usd"))
            state["spent"] += cost or 0
            return JudgeCall(
                content=resp.body["choices"][0]["message"]["content"] or "",
                request_id=mm["request_id"],
                provider=mm.get("provider"),
                model_ref=resp.body.get("model"),
                cost_usd=cost,
            )

        services.complete = judge

        def pairs() -> Iterator[_Pair]:
            for rep in range(int(config["repetitions"])):
                for case in cases:
                    parsed_input = CaseInput.model_validate(case.input)
                    messages = parsed_input.to_messages()
                    for target in targets:
                        if (target.id, case.id, rep) not in done:
                            yield _Pair(case, messages, target, rep, parsed_input.variables)

        work = pairs()
        lock = asyncio.Lock()

        async def next_pair() -> _Pair | None:
            async with lock:
                return next(work, None) if stop.code is None else None

        async def worker() -> None:
            while (pair := await next_pair()) is not None:
                cost = await self._run_pair(
                    run_id, org_id, principal, pair, parsed, services, stop, prompt_refs
                )
                state["spent"] += cost
                if cap is not None and state["spent"] >= cap:
                    stop.set("cost_cap_reached", f"Stopped at the run's cost cap of {cap} USD.")

        async def watch_cancel() -> None:
            while stop.code is None:
                await asyncio.sleep(CANCEL_POLL_S)
                async with self._sessionmaker() as session:
                    if await session.scalar(
                        select(EvaluationRun.cancel_requested).where(EvaluationRun.id == run_id)
                    ):
                        stop.set("cancelled", "Cancelled by a user.")

        watcher = asyncio.create_task(watch_cancel())
        try:
            concurrency = max(1, int(config.get("concurrency", 4)))
            await asyncio.gather(*(worker() for _ in range(concurrency)))
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await self._finish(run_id, stop)

    async def _spent(self, session: AsyncSession, run_id: uuid.UUID) -> Decimal:
        r = EvaluationResult
        target = await session.scalar(
            select(func.coalesce(func.sum(r.cost_usd), 0)).where(r.run_id == run_id)
        )
        judge = await session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        r.scores["llm_judge"]["details"]["judge_cost_usd"].astext.cast(
                            r.cost_usd.type
                        )
                    ),
                    0,
                )
            ).where(r.run_id == run_id)
        )
        return Decimal(target or 0) + Decimal(judge or 0)

    async def _run_pair(
        self,
        run_id: uuid.UUID,
        org_id: uuid.UUID,
        principal: Any,
        pair: _Pair,
        metrics: list[tuple[Metric, Any]],
        services: MetricServices,
        stop: _Stop,
        prompt_refs: dict[uuid.UUID, dict[str, Any]] | None = None,
    ) -> Decimal:
        """Execute and score one pair; returns the target call's cost (judge costs are added by
        the judge callback)."""
        request_id = uuid7()
        prompt: dict[str, Any] | None = None
        if pair.target.prompt_version_id is not None and prompt_refs:
            prompt = {
                **prompt_refs[pair.target.prompt_version_id],
                "variables": pair.variables or {},
            }
        started = time.monotonic()
        output: dict[str, Any] | None = None
        error: dict[str, Any] | None = None
        usage: dict[str, Any] = {}
        cost: Decimal | None = None
        try:
            body = chat_body(
                pair.target.model,
                [m.model_dump(mode="json", exclude_none=True) for m in pair.messages],
                pair.target.params,
                {
                    "evaluation_run_id": str(run_id),
                    "evaluation_case_id": str(pair.case.id),
                    "evaluation_target": pair.target.label,
                },
                prompt,
            )
            resp = await self._chat.complete(
                body, GatewayContext(principal, request_id, source="evaluation")
            )
            choice = resp.body["choices"][0]
            mm = resp.body["modelmesh"]
            usage = resp.body.get("usage") or {}
            cost = _decimal(mm.get("cost_usd"))
            output = {
                "content": choice["message"]["content"] or "",
                "finish_reason": choice.get("finish_reason"),
                "model": resp.body.get("model"),
                "provider": mm.get("provider"),
                "usage_source": mm.get("usage_source"),
                "fallback": mm.get("fallback", False),
            }
        except ValidationError as exc:
            error = {
                "type": "invalid_request_error",
                "code": "invalid_payload",
                "status": 400,
                "message": f"case cannot form a request: {exc.errors()[0]['msg']}"[
                    :MAX_ERROR_MESSAGE
                ],
            }
        except AppError as err:
            error = {
                "type": err.error_type,
                "code": err.code,
                "status": err.status_code,
                "message": err.message[:MAX_ERROR_MESSAGE],
            }
            if err.code == "budget_exceeded":
                stop.set(
                    "budget_exceeded",
                    "Stopped because a hard budget has no room for further calls.",
                )
        latency_ms = int((time.monotonic() - started) * 1000)

        scores: dict[str, Any] = {}
        if output is not None:
            data = ScoringInput(pair.messages, pair.case.reference, output["content"])
            for metric, cfg in metrics:
                scores[metric.name] = (await self._score(metric, cfg, data, services)).to_dict()
        judge = scores.get("llm_judge", {}).get("details") or None

        async with self._sessionmaker() as session:
            inserted = (
                await session.execute(
                    pg_insert(EvaluationResult)
                    .values(
                        id=uuid7(),
                        organization_id=org_id,
                        run_id=run_id,
                        target_id=pair.target.id,
                        case_id=pair.case.id,
                        repetition=pair.repetition,
                        request_id=request_id,
                        output=output,
                        error=error,
                        latency_ms=latency_ms,
                        input_tokens=usage.get("prompt_tokens") if output else None,
                        output_tokens=usage.get("completion_tokens") if output else None,
                        cost_usd=cost,
                        scores=scores,
                        judge=judge,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["run_id", "target_id", "case_id", "repetition"]
                    )
                    .returning(EvaluationResult.id)
                )
            ).scalar_one_or_none()
            await session.commit()
        EVAL_RESULTS.labels(outcome="error" if error else "success").inc()
        if inserted is None:  # another worker already wrote this pair (overlapping resume)
            return Decimal(0)
        return cost or Decimal(0)

    async def _score(
        self, metric: Metric, cfg: Any, data: ScoringInput, services: MetricServices
    ) -> MetricScore:
        try:
            return await metric.score(data, cfg, services)
        except AppError as err:  # the judge call itself failed
            return MetricScore(
                None,
                None,
                {
                    "unscored": "judge call failed",
                    "code": err.code,
                    "message": err.message[:MAX_ERROR_MESSAGE],
                },
            )
        except Exception as exc:
            log.warning("metric_failed", metric=metric.name, error=type(exc).__name__)
            return MetricScore(None, None, {"unscored": f"metric error: {type(exc).__name__}"})

    async def _finish(self, run_id: uuid.UUID, stop: _Stop) -> None:
        async with self._sessionmaker() as session:
            run = await session.get(EvaluationRun, run_id)
            assert run is not None
            run.status = "cancelled" if stop.code else "completed"
            if stop.code:
                run.error = {"code": stop.code, "message": stop.reason}
            run.cost_usd = await self._spent(session, run_id)
            await session.flush()
            summary = await compute_report(session, run, stop_reason=stop.reason)
            run.summary = summary
            run.limitations = summary["limitations"]
            run.finished_at = func.now()
            await session.commit()
        log.info("evaluation_run_finished", run_id=str(run_id), status=run.status, stop=stop.code)
