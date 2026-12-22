from __future__ import annotations

import random
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.core.settings import Settings
from app.providers.base import ProviderConfig
from app.providers.errors import ProviderError, ProviderErrorKind
from app.providers.http import ProviderTimeout
from app.providers.mock import MockProvider
from app.providers.registry import ProviderRegistry
from app.providers.schemas import ChatRequest, ChatResponse, StreamEvent
from app.reliability.breaker import BreakerConfig, CircuitBreaker
from app.reliability.executor import ExecutionFailedError, ExecutionResult, ReliableExecutor
from app.reliability.retry import RetryPolicy
from app.routing.types import Candidate, ResolvedPolicy, RoutingDecision
from tests.unit.routing.helpers import FakeStats, model


class Scripted(MockProvider):
    """Mock provider that fails with a scripted sequence of error kinds before succeeding."""

    def __init__(self, name: str, script: list[ProviderErrorKind | None]) -> None:
        super().__init__(ProviderConfig(name=name), rng=random.Random(0))
        self.script = list(script)
        self.calls: list[str] = []

    def _next(self, req: ChatRequest) -> None:
        self.calls.append(req.model)
        kind = self.script.pop(0) if self.script else None
        if kind is not None:
            raise ProviderError(
                kind,
                provider=self.name,
                retry_after_s=0.01 if kind.value == "rate_limited" else None,
            )

    async def complete(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> ChatResponse:
        self._next(req)
        return await super().complete(req.model_copy(update={"model": "echo"}), timeout=timeout)

    def stream(
        self, req: ChatRequest, *, timeout: ProviderTimeout | None = None
    ) -> AsyncIterator[StreamEvent]:
        self._next(req)
        return super().stream(req.model_copy(update={"model": "echo"}), timeout=timeout)


class Harness:
    def __init__(self, *providers: Scripted, breaker_config: BreakerConfig | None = None) -> None:
        self.stats = FakeStats()
        self.breaker = CircuitBreaker(breaker_config or BreakerConfig(min_calls=100), None)
        self.sleeps: list[float] = []

        async def sleep(s: float) -> None:
            self.sleeps.append(s)

        self.executor = ReliableExecutor(
            registry=ProviderRegistry(providers),
            breaker=self.breaker,
            stats=self.stats,
            settings=Settings(env="test"),
            rng=random.Random(0),
            sleep=sleep,
        )


def decision(*refs: str, **model_kw: Any) -> RoutingDecision:
    cands = [Candidate(model(r, **model_kw), max_output_tokens=16) for r in refs]
    return RoutingDecision(
        policy=ResolvedPolicy(id=None, name="t", strategy="priority", candidates=()),
        strategy="priority",
        candidates=cands,
        rejected=[],
        explanation="",
    )


REQ = ChatRequest.model_validate({"model": "x", "messages": [{"role": "user", "content": "hi"}]})


def build(c: Candidate) -> ChatRequest:
    return REQ.model_copy(update={"model": c.model.provider_model_id})


async def run(
    h: Harness, d: RoutingDecision, retry: RetryPolicy | None = None, deadline: float = 1e12
) -> ExecutionResult:
    return await h.executor.complete(d, build, deadline=deadline, retry=retry or RetryPolicy())


async def test_success_first_try() -> None:
    p = Scripted("a", [])
    h = Harness(p)
    result = await run(h, decision("a/m1"))
    assert result.response.content == "Echo: hi"
    assert [a.outcome for a in result.attempts] == ["success"]
    assert not result.fallback_used
    assert h.stats.recorded[0][:2] == ("a/m1", True)


async def test_retryable_error_is_retried_with_backoff() -> None:
    p = Scripted("a", [ProviderErrorKind.SERVER_ERROR])
    h = Harness(p)
    result = await run(h, decision("a/m1"))
    assert [a.outcome for a in result.attempts] == ["error", "success"]
    assert result.attempts[0].error_kind == "server_error"
    assert len(h.sleeps) == 1
    assert result.attempts[0].retry_delay_ms == int(h.sleeps[0] * 1000)


async def test_rate_limit_honors_retry_after() -> None:
    h = Harness(Scripted("a", [ProviderErrorKind.RATE_LIMITED]))
    await run(h, decision("a/m1"), RetryPolicy(base_delay_s=0.0, max_delay_s=0.0))
    assert h.sleeps == [0.01]


async def test_non_retryable_error_falls_back_without_retry() -> None:
    a, b = Scripted("a", [ProviderErrorKind.AUTHENTICATION]), Scripted("b", [])
    h = Harness(a, b)
    result = await run(h, decision("a/m1", "b/m2"))
    assert len(a.calls) == 1
    assert result.candidate.model.ref == "b/m2"
    assert result.fallback_used
    assert h.sleeps == []


async def test_exhausted_retries_then_fallback() -> None:
    a = Scripted("a", [ProviderErrorKind.OVERLOADED] * 5)
    b = Scripted("b", [])
    h = Harness(a, b)
    result = await run(h, decision("a/m1", "b/m2"))
    assert len(a.calls) == 2  # max_attempts_per_candidate
    assert [x.outcome for x in result.attempts] == ["error", "error", "success"]


async def test_client_errors_do_not_fall_back() -> None:
    a, b = Scripted("a", [ProviderErrorKind.INVALID_REQUEST]), Scripted("b", [])
    h = Harness(a, b)
    with pytest.raises(ExecutionFailedError) as exc:
        await run(h, decision("a/m1", "b/m2"))
    assert exc.value.reason == "not_fallback_eligible"
    assert exc.value.error is not None
    assert exc.value.error.kind is ProviderErrorKind.INVALID_REQUEST
    assert b.calls == []


async def test_content_filter_does_not_fall_back() -> None:
    a, b = Scripted("a", [ProviderErrorKind.CONTENT_FILTER]), Scripted("b", [])
    with pytest.raises(ExecutionFailedError):
        await run(Harness(a, b), decision("a/m1", "b/m2"))
    assert b.calls == []


async def test_context_length_falls_back_only_to_larger_context() -> None:
    a = Scripted("a", [ProviderErrorKind.CONTEXT_LENGTH])
    small, big = Scripted("small", []), Scripted("big", [])
    h = Harness(a, small, big)
    d = decision("a/m1", "small/m", "big/m")
    d.candidates[0].model = model("a/m1", context=8000)
    d.candidates[1].model = model("small/m", context=8000)
    d.candidates[2].model = model("big/m", context=200_000)
    result = await run(h, d)
    assert small.calls == []
    assert result.candidate.model.ref == "big/m"


async def test_total_attempt_cap() -> None:
    providers = [Scripted(n, [ProviderErrorKind.SERVER_ERROR] * 5) for n in "abc"]
    h = Harness(*providers)
    with pytest.raises(ExecutionFailedError) as exc:
        await run(h, decision("a/m", "b/m", "c/m"), RetryPolicy(max_total_attempts=3))
    assert sum(len(p.calls) for p in providers) == 3
    assert exc.value.reason == "all_failed"


async def test_open_circuit_is_skipped() -> None:
    a, b = Scripted("a", []), Scripted("b", [])
    h = Harness(a, b, breaker_config=BreakerConfig(min_calls=1, failure_rate=0.5))
    await h.breaker.allow("a/m1")
    await h.breaker.record_failure("a/m1")
    result = await run(h, decision("a/m1", "b/m2"))
    assert a.calls == []
    assert [x.outcome for x in result.attempts] == ["skipped_circuit_open", "success"]


async def test_all_circuits_open() -> None:
    a = Scripted("a", [])
    h = Harness(a, breaker_config=BreakerConfig(min_calls=1, failure_rate=0.5))
    await h.breaker.allow("a/m1")
    await h.breaker.record_failure("a/m1")
    with pytest.raises(ExecutionFailedError) as exc:
        await run(h, decision("a/m1"))
    assert exc.value.reason == "circuit_open"


async def test_failures_feed_the_breaker_but_client_errors_do_not() -> None:
    a = Scripted("a", [ProviderErrorKind.INVALID_REQUEST] * 10)
    h = Harness(a, breaker_config=BreakerConfig(min_calls=2, failure_rate=0.5))
    for _ in range(3):
        with pytest.raises(ExecutionFailedError):
            await run(h, decision("a/m1"))
    assert not await h.breaker.is_open("a/m1")
    b = Scripted("b", [ProviderErrorKind.SERVER_ERROR] * 10)
    h2 = Harness(b, breaker_config=BreakerConfig(min_calls=2, failure_rate=0.5))
    with pytest.raises(ExecutionFailedError):
        await run(h2, decision("b/m1"))
    h2.breaker.clear_local_mirror()
    assert await h2.breaker.is_open("b/m1")


async def test_deadline_stops_the_loop() -> None:
    a = Scripted("a", [])
    with pytest.raises(ExecutionFailedError) as exc:
        await run(Harness(a), decision("a/m1"), deadline=0.0)
    assert exc.value.reason == "deadline"
    assert a.calls == []


async def test_stream_falls_back_before_first_event() -> None:
    a, b = Scripted("a", [ProviderErrorKind.OVERLOADED] * 2), Scripted("b", [])
    h = Harness(a, b)
    start = await h.executor.start_stream(
        decision("a/m1", "b/m2"), build, deadline=1e12, retry=RetryPolicy()
    )
    assert start.candidate.model.ref == "b/m2"
    assert start.fallback_used
    rest = [e async for e in start.events]
    assert start.first_event is not None
    assert rest  # remaining events still flow


async def test_finish_stream_records_mid_stream_failure() -> None:
    a = Scripted("a", [])
    h = Harness(a, breaker_config=BreakerConfig(min_calls=1, failure_rate=0.5))
    start = await h.executor.start_stream(
        decision("a/m1"), build, deadline=1e12, retry=RetryPolicy()
    )
    err = ProviderError(ProviderErrorKind.CONNECTION, provider="a")
    await h.executor.finish_stream(start, error=err, total_latency_s=0.1)
    assert start.attempts[-1].outcome == "error"
    assert start.attempts[-1].possibly_billed
    h.breaker.clear_local_mirror()
    assert await h.breaker.is_open("a/m1")


# --- budget admission hook -------------------------------------------------------------------


async def test_budget_denied_candidate_is_skipped_for_a_cheaper_fallback() -> None:
    a, b = Scripted("a", []), Scripted("b", [])
    h = Harness(a, b)
    seen: list[str] = []

    async def admit(c: Candidate) -> bool:
        seen.append(c.model.ref)
        return c.model.ref != "a/m1"

    result = await h.executor.complete(
        decision("a/m1", "b/m2"), build, deadline=1e12, retry=RetryPolicy(), admit=admit
    )
    assert result.candidate.model.ref == "b/m2"
    assert [x.outcome for x in result.attempts] == ["skipped_budget", "success"]
    assert a.calls == []
    assert seen == ["a/m1", "b/m2"]


async def test_all_candidates_denied_by_budget() -> None:
    h = Harness(Scripted("a", []), Scripted("b", []))

    async def deny(c: Candidate) -> bool:
        return False

    with pytest.raises(ExecutionFailedError) as exc:
        await h.executor.complete(
            decision("a/m1", "b/m2"), build, deadline=1e12, retry=RetryPolicy(), admit=deny
        )
    assert exc.value.reason == "budget_exceeded"
    assert [x.outcome for x in exc.value.attempts] == ["skipped_budget", "skipped_budget"]


async def test_admit_error_aborts_and_releases_breaker_probe() -> None:
    h = Harness(Scripted("a", []))

    async def boom(c: Candidate) -> bool:
        raise RuntimeError("budget backend down")

    with pytest.raises(RuntimeError):
        await h.executor.complete(
            decision("a/m1"), build, deadline=1e12, retry=RetryPolicy(), admit=boom
        )
    # The breaker is still closed and usable.
    assert await h.breaker.allow("a/m1")
