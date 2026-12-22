"""Persists one ``requests`` row plus its ``request_attempts`` in a single transaction.

Prompt and completion text is never stored here (payload logging is opt-in, Phase 9).
A failed write is logged and counted but does not fail the client response: the provider has
already produced (and possibly billed) the answer by the time we write.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.models import RequestAttempt, RequestLog
from app.observability.logging import get_logger
from app.observability.metrics import REQUEST_LOG_FAILURES
from app.reliability.executor import AttemptRecord

log = get_logger("modelmesh.gateway.request_log")


@dataclass(slots=True)
class RequestLogEntry:
    id: uuid.UUID
    organization_id: uuid.UUID
    project_id: uuid.UUID
    api_key_id: uuid.UUID | None
    endpoint: str
    requested_model: str
    stream: bool
    status: str = "success"
    http_status: int = 200
    client_request_id: str | None = None
    end_user: str | None = None
    routing_policy_id: uuid.UUID | None = None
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
    routing_decision: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    attempts: list[AttemptRecord] = field(default_factory=list)


class RequestLogWriter:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def write(self, e: RequestLogEntry) -> bool:
        try:
            async with self._sessionmaker() as session:
                session.add(
                    RequestLog(
                        id=e.id,
                        client_request_id=e.client_request_id,
                        organization_id=e.organization_id,
                        project_id=e.project_id,
                        api_key_id=e.api_key_id,
                        end_user=e.end_user,
                        endpoint=e.endpoint,
                        requested_model=e.requested_model,
                        routing_policy_id=e.routing_policy_id,
                        final_provider=e.final_provider,
                        final_model_id=e.final_model_id,
                        status=e.status,
                        http_status=e.http_status,
                        error_type=e.error_type,
                        error_code=e.error_code,
                        stream=e.stream,
                        attempt_count=sum(a.outcome in ("success", "error") for a in e.attempts),
                        fallback_used=e.fallback_used,
                        latency_ms=e.latency_ms,
                        ttft_ms=e.ttft_ms,
                        gateway_overhead_ms=e.gateway_overhead_ms,
                        input_tokens=e.input_tokens,
                        output_tokens=e.output_tokens,
                        cached_input_tokens=e.cached_input_tokens,
                        usage_source=e.usage_source,
                        cost_usd=e.cost_usd,
                        routing_decision=e.routing_decision,
                        metadata_=e.metadata,
                    )
                )
                await session.flush()  # parent row before attempts (no ORM relationship)
                session.add_all(
                    RequestAttempt(
                        id=a.id,
                        request_id=e.id,
                        organization_id=e.organization_id,
                        attempt_no=a.attempt_no,
                        provider=a.candidate.model.provider,
                        model_id=a.candidate.model.id,
                        outcome=a.outcome,
                        error_kind=a.error_kind,
                        http_status=a.http_status,
                        latency_ms=a.latency_ms,
                        retry_delay_ms=a.retry_delay_ms,
                        possibly_billed=a.possibly_billed,
                        started_at=a.started_at,
                    )
                    for a in e.attempts
                )
                await session.commit()
            return True
        except (SQLAlchemyError, OSError) as exc:
            REQUEST_LOG_FAILURES.inc()
            log.error("request_log_write_failed", request_id=str(e.id), error=type(exc).__name__)
            return False
