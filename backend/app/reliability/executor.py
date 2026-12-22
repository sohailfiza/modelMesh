"""Attempt loop: retries, circuit breaking and fallback across routed candidates (LLD §5.1).

One loop serves both non-streaming calls and stream starts. A stream counts as started once the
first event arrives; until then it can still be retried or fall back, because nothing has been
sent to the client. Failures after that point are reported with ``finish_stream``.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.ids import uuid7
from app.core.settings import Settings
from app.core.time import utcnow
from app.observability.logging import get_logger
from app.observability.metrics import FALLBACKS, PROVIDER_ATTEMPTS, PROVIDER_LATENCY, RETRIES
from app.observability.tracing import add_event, end_attempt_span, start_span, use_span
from app.providers.errors import ProviderError, ProviderErrorKind
from app.providers.http import ProviderTimeout
from app.providers.registry import ProviderRegistry
from app.providers.schemas import ChatRequest, ChatResponse, StreamEvent
from app.reliability.breaker import CircuitBreaker
from app.reliability.retry import RetryPolicy
from app.routing.stats import ModelStatsStore
from app.routing.types import Candidate, RoutingDecision

log = get_logger("modelmesh.reliability.executor")


@dataclass(slots=True)
class AttemptRecord:
    attempt_no: int
    candidate: Candidate
    outcome: str  # success | error | skipped_circuit_open | skipped_budget
    started_at: datetime
    error_kind: str | None = None
    http_status: int | None = None
    latency_ms: int | None = None
    retry_delay_ms: int | None = None
    possibly_billed: bool = False
    id: Any = field(default_factory=uuid7)


class ExecutionFailedError(Exception):
    """Every candidate failed, was skipped, or the deadline / attempt cap was hit."""

    def __init__(
        self, reason: str, attempts: list[AttemptRecord], error: ProviderError | None
    ) -> None:
        # all_failed | not_fallback_eligible | deadline | circuit_open | budget_exceeded
        self.reason = reason
        self.attempts = attempts
        self.error = error
        super().__init__(reason)


@dataclass(slots=True)
class ExecutionResult:
    response: ChatResponse
    candidate: Candidate
    attempts: list[AttemptRecord]
    provider_time_s: float

    @property
    def fallback_used(self) -> bool:
        return self.candidate is not self.attempts[0].candidate if self.attempts else False


@dataclass(slots=True)
class StreamStart:
    candidate: Candidate
    attempts: list[AttemptRecord]
    first_event: StreamEvent
    events: AsyncIterator[StreamEvent]
    provider_time_s: float  # until the first event
    started_monotonic: float

    @property
    def fallback_used(self) -> bool:
        return self.candidate is not self.attempts[0].candidate


RequestBuilder = Callable[[Candidate], ChatRequest]
# Called before the first attempt on each candidate. False skips the candidate
# (budget-aware fallback); raising aborts the whole execution.
AdmitHook = Callable[[Candidate], Awaitable[bool]]


class ReliableExecutor:
    def __init__(
        self,
        *,
        registry: ProviderRegistry,
        breaker: CircuitBreaker,
        stats: ModelStatsStore,
        settings: Settings,
        rng: random.Random | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._breaker = breaker
        self._stats = stats
        self._settings = settings
        self._rng = rng or random.Random()  # noqa: S311 - jitter, not security
        self._sleep = sleep
        self._clock = clock

    def _timeout(self, cand: Candidate, remaining: float) -> ProviderTimeout:
        s = self._settings
        read = min(cand.timeout_s or s.provider_read_timeout_s, remaining)
        return ProviderTimeout(
            connect=min(s.provider_connect_timeout_s, remaining),
            read=read,
            write=min(s.provider_write_timeout_s, remaining),
            pool=min(s.provider_pool_timeout_s, remaining),
        )

    async def complete(
        self,
        decision: RoutingDecision,
        build: RequestBuilder,
        *,
        deadline: float,
        retry: RetryPolicy,
        admit: AdmitHook | None = None,
    ) -> ExecutionResult:
        async def call(cand: Candidate, timeout: ProviderTimeout, remaining: float) -> ChatResponse:
            adapter = self._registry.get(cand.model.provider)
            try:
                async with asyncio.timeout(remaining):
                    return await adapter.complete(build(cand), timeout=timeout)
            except TimeoutError as exc:
                raise ProviderError(
                    ProviderErrorKind.TIMEOUT,
                    provider=cand.model.provider,
                    message="request deadline reached",
                    possibly_billed=True,
                ) from exc

        response, cand, attempts, provider_s = await self._run(
            decision, call, deadline=deadline, retry=retry, admit=admit
        )
        await self._stats.record(cand.model.ref, ok=True, latency_ms=provider_s * 1000)
        result = ExecutionResult(response, cand, attempts, provider_s)
        if result.fallback_used:
            FALLBACKS.inc()
        return result

    async def start_stream(
        self,
        decision: RoutingDecision,
        build: RequestBuilder,
        *,
        deadline: float,
        retry: RetryPolicy,
        admit: AdmitHook | None = None,
    ) -> StreamStart:
        async def call(
            cand: Candidate, timeout: ProviderTimeout, remaining: float
        ) -> tuple[StreamEvent, AsyncIterator[StreamEvent]]:
            adapter = self._registry.get(cand.model.provider)
            events = adapter.stream(build(cand), timeout=timeout)
            try:
                async with asyncio.timeout(remaining):
                    first = await anext(events)
            except StopAsyncIteration as exc:
                raise ProviderError(
                    ProviderErrorKind.INVALID_RESPONSE,
                    provider=cand.model.provider,
                    message="stream ended before any event",
                ) from exc
            except TimeoutError as exc:
                await _aclose(events)
                raise ProviderError(
                    ProviderErrorKind.TIMEOUT,
                    provider=cand.model.provider,
                    message="request deadline reached before the first event",
                    possibly_billed=True,
                ) from exc
            except BaseException:
                await _aclose(events)
                raise
            return first, events

        started = self._clock()
        (first, events), cand, attempts, provider_s = await self._run(
            decision, call, deadline=deadline, retry=retry, admit=admit
        )
        start = StreamStart(cand, attempts, first, events, provider_s, started)
        if start.fallback_used:
            FALLBACKS.inc()
        return start

    async def finish_stream(
        self, start: StreamStart, *, error: ProviderError | None, total_latency_s: float
    ) -> None:
        """Record the outcome of a stream after its first event (breaker + stats)."""
        ref = start.candidate.model.ref
        if error is None:
            await self._stats.record(ref, ok=True, latency_ms=total_latency_s * 1000)
            return
        PROVIDER_ATTEMPTS.labels(
            provider=start.candidate.model.provider, model=ref, outcome=error.kind.value
        ).inc()
        if error.policy.trips_breaker:
            await self._breaker.record_failure(ref)
            await self._stats.record(ref, ok=False, latency_ms=None)
        last = start.attempts[-1]
        last.outcome = "error"
        last.error_kind = error.kind.value
        last.http_status = error.status_code
        last.possibly_billed = True  # output was already being generated

    # --- the loop --------------------------------------------------------------------------

    async def _run[T](
        self,
        decision: RoutingDecision,
        call: Callable[[Candidate, ProviderTimeout, float], Awaitable[T]],
        *,
        deadline: float,
        retry: RetryPolicy,
        admit: AdmitHook | None = None,
    ) -> tuple[T, Candidate, list[AttemptRecord], float]:
        attempts: list[AttemptRecord] = []
        budget_denied = False
        last_error: ProviderError | None = None
        failed_context: int | None = None
        total = 0
        any_attempted = False

        for index, cand in enumerate(decision.candidates):
            ref = cand.model.ref
            if index > 0 and last_error is not None:
                if not last_error.fallback_eligible:
                    raise ExecutionFailedError("not_fallback_eligible", attempts, last_error)
                if (
                    last_error.kind is ProviderErrorKind.CONTEXT_LENGTH
                    and failed_context is not None
                    and cand.model.context_window <= failed_context
                ):
                    continue  # only a larger context window can help
            if not await self._breaker.allow(ref):
                attempts.append(
                    AttemptRecord(len(attempts) + 1, cand, "skipped_circuit_open", utcnow())
                )
                add_event("candidate_skipped", model=ref, reason="circuit_open")
                continue
            try:
                admitted = admit is None or await admit(cand)
            except BaseException:
                await self._breaker.release(ref)
                raise
            if not admitted:
                await self._breaker.release(ref)
                attempts.append(AttemptRecord(len(attempts) + 1, cand, "skipped_budget", utcnow()))
                add_event("candidate_skipped", model=ref, reason="budget")
                budget_denied = True
                continue

            for attempt in range(1, retry.max_attempts_per_candidate + 1):
                remaining = deadline - self._clock()
                if remaining <= 0:
                    await self._breaker.release(ref)
                    raise ExecutionFailedError("deadline", attempts, last_error)
                if total >= retry.max_total_attempts:
                    await self._breaker.release(ref)
                    raise ExecutionFailedError("all_failed", attempts, last_error)
                if attempt > 1 and not await self._breaker.allow(ref):
                    break
                total += 1
                any_attempted = True
                record = AttemptRecord(len(attempts) + 1, cand, "success", utcnow())
                attempts.append(record)
                t0 = self._clock()
                attempt_span = start_span(
                    "modelmesh.provider.attempt",
                    gen_ai__system=cand.model.provider,
                    gen_ai__request__model=cand.model.provider_model_id,
                    modelmesh__model=ref,
                    modelmesh__attempt_no=record.attempt_no,
                    modelmesh__candidate_index=index,
                )
                try:
                    with use_span(attempt_span, end_on_exit=False):
                        result = await call(cand, self._timeout(cand, remaining), remaining)
                except ProviderError as exc:
                    end_attempt_span(attempt_span, exc.kind.value, exc.status_code)
                    elapsed = self._clock() - t0
                    record.outcome = "error"
                    record.error_kind = exc.kind.value
                    record.http_status = exc.status_code
                    record.latency_ms = int(elapsed * 1000)
                    record.possibly_billed = exc.possibly_billed
                    PROVIDER_ATTEMPTS.labels(
                        provider=cand.model.provider, model=ref, outcome=exc.kind.value
                    ).inc()
                    if exc.policy.trips_breaker:
                        await self._breaker.record_failure(ref)
                        await self._stats.record(ref, ok=False, latency_ms=None)
                    else:
                        await self._breaker.release(ref)
                    last_error = exc
                    if exc.kind is ProviderErrorKind.CONTEXT_LENGTH:
                        failed_context = cand.model.context_window
                    log.info(
                        "provider_attempt_failed",
                        provider=cand.model.provider,
                        model=ref,
                        kind=exc.kind.value,
                        attempt=attempt,
                    )
                    if not exc.retryable or attempt == retry.max_attempts_per_candidate:
                        break
                    delay = retry.delay(attempt, exc.retry_after_s, self._rng)
                    if delay is None or self._clock() + delay >= deadline:
                        break
                    record.retry_delay_ms = int(delay * 1000)
                    RETRIES.labels(provider=cand.model.provider, error_kind=exc.kind.value).inc()
                    await self._sleep(delay)
                    continue
                except BaseException as exc:
                    end_attempt_span(attempt_span, type(exc).__name__, None)
                    raise
                end_attempt_span(attempt_span, None, None)
                elapsed = self._clock() - t0
                record.latency_ms = int(elapsed * 1000)
                PROVIDER_ATTEMPTS.labels(
                    provider=cand.model.provider, model=ref, outcome="success"
                ).inc()
                PROVIDER_LATENCY.labels(provider=cand.model.provider, model=ref).observe(elapsed)
                await self._breaker.record_success(ref)
                return result, cand, attempts, elapsed

        if not any_attempted and last_error is None:
            reason = "budget_exceeded" if budget_denied else "circuit_open"
            raise ExecutionFailedError(reason, attempts, None)
        if last_error is not None and not last_error.fallback_eligible:
            raise ExecutionFailedError("not_fallback_eligible", attempts, last_error)
        raise ExecutionFailedError("all_failed", attempts, last_error)


async def _aclose(events: AsyncIterator[StreamEvent]) -> None:
    aclose = getattr(events, "aclose", None)
    if aclose is not None:
        await aclose()
