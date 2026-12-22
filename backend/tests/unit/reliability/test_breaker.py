"""Circuit breaker state machine (in-process backend). The Redis Lua backend runs the same
scenarios in tests/integration/test_breaker_redis.py."""

import pytest

from app.reliability.breaker import BreakerConfig, BreakerState, CircuitBreaker

CONFIG = BreakerConfig(
    window_s=60,
    min_calls=4,
    failure_rate=0.5,
    recovery_s=10,
    max_recovery_s=40,
    half_open_max_probes=2,
    half_open_successes=2,
)


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def breaker(clock: Clock) -> CircuitBreaker:
    return CircuitBreaker(CONFIG, None, clock=clock)


async def fail(b: CircuitBreaker, n: int, key: str = "p/m") -> None:
    for _ in range(n):
        assert await b.allow(key)
        await b.record_failure(key)


async def test_opens_after_min_calls_and_failure_rate(breaker: CircuitBreaker) -> None:
    await fail(breaker, 3)
    assert await breaker.state("p/m") is BreakerState.CLOSED  # below min_calls
    await fail(breaker, 1)
    assert await breaker.state("p/m") is BreakerState.OPEN
    assert not await breaker.allow("p/m")
    assert await breaker.is_open("p/m")


async def test_successes_keep_it_closed(breaker: CircuitBreaker) -> None:
    for _ in range(6):
        await breaker.allow("p/m")
        await breaker.record_success("p/m")
    await fail(breaker, 4)  # 4 of 10 failed = 40% < 50%
    assert await breaker.state("p/m") is BreakerState.CLOSED


async def test_window_expires_old_failures(breaker: CircuitBreaker, clock: Clock) -> None:
    await fail(breaker, 3)
    clock.t += 61
    await fail(breaker, 1)
    assert await breaker.state("p/m") is BreakerState.CLOSED


async def test_half_open_probes_and_recovery(breaker: CircuitBreaker, clock: Clock) -> None:
    await fail(breaker, 4)
    clock.t += 10.5
    breaker.clear_local_mirror()
    assert await breaker.allow("p/m")  # half-open probe 1
    assert await breaker.allow("p/m")  # probe 2
    assert not await breaker.allow("p/m")  # probe limit
    assert await breaker.state("p/m") is BreakerState.HALF_OPEN
    await breaker.record_success("p/m")
    await breaker.record_success("p/m")
    assert await breaker.state("p/m") is BreakerState.CLOSED


async def test_half_open_failure_reopens_with_doubled_timeout(
    breaker: CircuitBreaker, clock: Clock
) -> None:
    await fail(breaker, 4)
    clock.t += 10.5
    assert await breaker.allow("p/m")
    await breaker.record_failure("p/m")
    assert await breaker.state("p/m") is BreakerState.OPEN
    clock.t += 15  # less than the doubled 20 s
    breaker.clear_local_mirror()
    assert not await breaker.allow("p/m")
    clock.t += 6
    assert await breaker.allow("p/m")


async def test_recovery_timeout_is_capped(breaker: CircuitBreaker, clock: Clock) -> None:
    await fail(breaker, 4)
    for _ in range(5):  # 10 -> 20 -> 40 -> 40 ...
        clock.t += 41
        assert await breaker.allow("p/m")
        await breaker.record_failure("p/m")
    clock.t += 40.5
    assert await breaker.allow("p/m")


async def test_release_frees_a_probe_without_counting(
    breaker: CircuitBreaker, clock: Clock
) -> None:
    await fail(breaker, 4)
    clock.t += 10.5
    assert await breaker.allow("p/m")
    assert await breaker.allow("p/m")
    await breaker.release("p/m")
    assert await breaker.allow("p/m")
    assert await breaker.state("p/m") is BreakerState.HALF_OPEN


async def test_keys_are_independent(breaker: CircuitBreaker) -> None:
    await fail(breaker, 4, "a/x")
    assert await breaker.state("a/x") is BreakerState.OPEN
    assert await breaker.state("b/y") is BreakerState.CLOSED
