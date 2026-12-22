"""Persists one ``requests`` row with its ``request_attempts``, ``usage_records``, budget
reservation outcome and budget alerts in a single transaction (DATABASE_DESIGN §5).

Prompt and completion text is stored only when payload logging is enabled for the tenant
(``app.gateway.payloads``), in ``request_payloads``.
A failed write is logged and counted but does not fail the client response: the provider has
already produced (and possibly billed) the answer by the time we write.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.audit.service import SYSTEM_ACTOR, record_audit
from app.budgets.manager import Reservation
from app.core.time import utcnow
from app.database.models import (
    BudgetAlert,
    BudgetReservation,
    ExperimentAssignment,
    RequestAttempt,
    RequestLog,
    RequestPayload,
    UsageRecord,
)
from app.database.tenant_scope import tenant_session
from app.experiments.assign import Assignment
from app.gateway.payloads import PayloadRecord
from app.observability.logging import get_logger
from app.observability.metrics import REQUEST_LOG_FAILURES
from app.reliability.executor import AttemptRecord

log = get_logger("modelmesh.gateway.request_log")


@dataclass(slots=True)
class UsageRow:
    provider: str
    model_id: uuid.UUID | None
    input_tokens: int
    output_tokens: int
    usage_source: str
    cost_usd: Decimal | None
    pricing_id: uuid.UUID | None
    attempt_id: uuid.UUID | None = None
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(slots=True)
class RequestLogEntry:
    id: uuid.UUID
    organization_id: uuid.UUID
    project_id: uuid.UUID
    api_key_id: uuid.UUID | None
    endpoint: str
    requested_model: str
    stream: bool
    source: str = "gateway"  # gateway | evaluation | prompt_test
    status: str = "success"
    http_status: int = 200
    client_request_id: str | None = None
    end_user: str | None = None
    routing_policy_id: uuid.UUID | None = None
    prompt_version_id: uuid.UUID | None = None
    assignment: Assignment | None = None
    final_provider: str | None = None
    final_model_id: uuid.UUID | None = None
    error_type: str | None = None
    error_code: str | None = None
    fallback_used: bool = False
    latency_ms: int = 0
    ttft_ms: int | None = None
    gateway_overhead_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    usage_source: str | None = None
    cost_usd: Decimal | None = None
    cache_result: str | None = None
    cache_similarity: float | None = None
    routing_decision: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    attempts: list[AttemptRecord] = field(default_factory=list)
    usage: list[UsageRow] = field(default_factory=list)
    reservation: Reservation | None = None
    payload: PayloadRecord | None = None


class RequestLogWriter:
    """Writes request rows. Inserts use SQLAlchemy's bulk ORM ``insert()`` (no unit-of-work
    bookkeeping) in one transaction.

    With ``background=True`` (opt-in, ``REQUEST_LOG_BACKGROUND``; gateway traffic only),
    ``submit`` schedules the write and returns, so the client's response does not wait on the
    Postgres commit. Up to ``max_pending`` writes may be in flight (keep it below the pool size);
    beyond that ``submit`` writes inline, so an overloaded gateway slows down instead of queueing
    writes that would starve request handling of database connections. ``drain`` waits for
    in-flight writes and is called at shutdown.

    The trade-off: a crash between the response and the commit loses that request's row (and
    its usage record), as a failed synchronous write would; budgets were already settled in
    Redis and reconcile from usage records.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        background: bool = False,
        max_pending: int = 8,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._background = background
        self._max_pending = max_pending
        self._pending: set[asyncio.Task[bool]] = set()

    async def submit(self, e: RequestLogEntry) -> None:
        if not self._background or e.source != "gateway" or len(self._pending) >= self._max_pending:
            await self.write(e)
            return
        task = asyncio.create_task(self.write(e), name=f"request-log-{e.id}")
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def drain(self, timeout_s: float = 10.0) -> None:
        if self._pending:
            await asyncio.wait(set(self._pending), timeout=timeout_s)

    @property
    def pending(self) -> int:
        return len(self._pending)

    async def write(self, e: RequestLogEntry) -> bool:
        try:
            async with tenant_session(self._sessionmaker, e.organization_id) as session:
                await session.execute(insert(RequestLog), [self._request_row(e)])
                if e.assignment is not None:
                    await session.execute(
                        insert(ExperimentAssignment),
                        [
                            {
                                "request_id": e.id,
                                "organization_id": e.organization_id,
                                "experiment_id": e.assignment.experiment_id,
                                "variant_id": e.assignment.variant.id,
                                "unit_id": e.assignment.unit_id[:256],
                                "bucket": e.assignment.bucket,
                            }
                        ],
                    )
                if e.attempts:
                    await session.execute(
                        insert(RequestAttempt),
                        [
                            {
                                "id": a.id,
                                "request_id": e.id,
                                "organization_id": e.organization_id,
                                "attempt_no": a.attempt_no,
                                "provider": a.candidate.model.provider,
                                "model_id": a.candidate.model.id,
                                "outcome": a.outcome,
                                "error_kind": a.error_kind,
                                "http_status": a.http_status,
                                "latency_ms": a.latency_ms,
                                "retry_delay_ms": a.retry_delay_ms,
                                "possibly_billed": a.possibly_billed,
                                "started_at": a.started_at,
                            }
                            for a in e.attempts
                        ],
                    )
                await self._add_usage_and_budget(session, e)
                if e.payload is not None:
                    await session.execute(
                        insert(RequestPayload),
                        [
                            {
                                "request_id": e.id,
                                "organization_id": e.organization_id,
                                "request_body": e.payload.request_body,
                                "response_body": e.payload.response_body,
                                "expires_at": e.payload.expires_at,
                            }
                        ],
                    )
                await session.commit()
            return True
        except (SQLAlchemyError, OSError) as exc:
            REQUEST_LOG_FAILURES.inc()
            log.error("request_log_write_failed", request_id=str(e.id), error=type(exc).__name__)
            return False

    @staticmethod
    def _request_row(e: RequestLogEntry) -> dict[str, Any]:
        return {
            "id": e.id,
            "client_request_id": e.client_request_id,
            "organization_id": e.organization_id,
            "project_id": e.project_id,
            "api_key_id": e.api_key_id,
            "end_user": e.end_user,
            "source": e.source,
            "endpoint": e.endpoint,
            "requested_model": e.requested_model,
            "routing_policy_id": e.routing_policy_id,
            "prompt_version_id": e.prompt_version_id,
            "final_provider": e.final_provider,
            "final_model_id": e.final_model_id,
            "status": e.status,
            "http_status": e.http_status,
            "error_type": e.error_type,
            "error_code": e.error_code,
            "stream": e.stream,
            "attempt_count": sum(a.outcome in ("success", "error") for a in e.attempts),
            "fallback_used": e.fallback_used,
            "latency_ms": e.latency_ms,
            "ttft_ms": e.ttft_ms,
            "gateway_overhead_ms": e.gateway_overhead_ms,
            "input_tokens": e.input_tokens,
            "output_tokens": e.output_tokens,
            "cached_input_tokens": e.cached_input_tokens,
            "usage_source": e.usage_source,
            "cost_usd": e.cost_usd,
            "cache_result": e.cache_result,
            "cache_similarity": e.cache_similarity,
            "routing_decision": e.routing_decision,
            "metadata_": e.metadata,
        }

    @staticmethod
    async def _add_usage_and_budget(session: AsyncSession, e: RequestLogEntry) -> None:
        if e.usage:
            await session.execute(
                insert(UsageRecord),
                [
                    {
                        "request_id": e.id,
                        "attempt_id": u.attempt_id,
                        "organization_id": e.organization_id,
                        "project_id": e.project_id,
                        "api_key_id": e.api_key_id,
                        "source": e.source,
                        "provider": u.provider,
                        "model_id": u.model_id,
                        "input_tokens": u.input_tokens,
                        "output_tokens": u.output_tokens,
                        "cached_input_tokens": u.cached_input_tokens,
                        "cache_write_tokens": u.cache_write_tokens,
                        "usage_source": u.usage_source,
                        "pricing_id": u.pricing_id,
                        "cost_usd": u.cost_usd,
                    }
                    for u in e.usage
                ],
            )
        r = e.reservation
        if r is None or not r.active or r.status is None:
            return
        session.add(
            BudgetReservation(
                id=r.request_id,
                organization_id=e.organization_id,
                request_id=e.id,
                budget_ids=r.budget_ids,
                estimated_cost=r.estimated_cost,
                actual_cost=r.actual_cost,
                status=r.status,
                settled_at=utcnow(),
            )
        )
        for c in r.crossings:
            # Redis HSETNX already makes crossings unique; ON CONFLICT covers reconciliation
            # resets that clear the Redis markers.
            stmt = pg_insert(BudgetAlert).values(
                budget_id=c.budget.id,
                organization_id=e.organization_id,
                period_key=c.period_key,
                threshold=c.threshold,
                spent_at_crossing=c.spent_usd,
            )
            await session.execute(stmt.on_conflict_do_nothing())
            record_audit(
                session,
                actor=SYSTEM_ACTOR,
                action="budget.threshold_crossed",
                organization_id=e.organization_id,
                target_type="budget",
                target_id=c.budget.id,
                changes={
                    "period": c.period_key,
                    "threshold": str(c.threshold),
                    "spent_usd": str(c.spent_usd),
                    "limit_usd": str(c.budget.limit_usd),
                },
            )
