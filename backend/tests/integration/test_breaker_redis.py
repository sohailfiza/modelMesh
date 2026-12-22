"""The Redis Lua breaker backend must behave exactly like the in-process one."""

from __future__ import annotations

import asyncio

import pytest

from app.core.redis import RedisClient
from app.reliability.breaker import BreakerConfig, BreakerState, CircuitBreaker
from tests.unit.reliability.test_breaker import CONFIG, Clock


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def breaker(redis: RedisClient, clock: Clock) -> CircuitBreaker:
    return CircuitBreaker(CONFIG, redis, clock=clock)


async def fail(b: CircuitBreaker, n: int, key: str = "p/m") -> None:
    for _ in range(n):
        assert await b.allow(key)
        await b.record_failure(key)


async def test_open_half_open_close_cycle(breaker: CircuitBreaker, clock: Clock) -> None:
    await fail(breaker, 3)
    assert await breaker.state("p/m") is BreakerState.CLOSED
    await fail(breaker, 1)
    breaker.clear_local_mirror()
    assert await breaker.state("p/m") is BreakerState.OPEN
    assert not await breaker.allow("p/m")
    clock.t += 10.5
    assert await breaker.allow("p/m")
    assert await breaker.allow("p/m")
    assert not await breaker.allow("p/m")
    await breaker.record_success("p/m")
    await breaker.record_success("p/m")
    breaker.clear_local_mirror()
    assert await breaker.state("p/m") is BreakerState.CLOSED


async def test_half_open_failure_doubles_timeout(breaker: CircuitBreaker, clock: Clock) -> None:
    await fail(breaker, 4)
    clock.t += 10.5
    assert await breaker.allow("p/m")
    await breaker.record_failure("p/m")
    clock.t += 15
    assert not await breaker.allow("p/m")
    clock.t += 6
    assert await breaker.allow("p/m")


async def test_state_is_shared_between_replicas(redis: RedisClient, clock: Clock) -> None:
    replica_a = CircuitBreaker(CONFIG, redis, clock=clock)
    replica_b = CircuitBreaker(CONFIG, redis, clock=clock)
    await fail(replica_a, 4)
    assert await replica_b.is_open("p/m")
    assert not await replica_b.allow("p/m")


async def test_concurrent_probes_are_limited_across_replicas(
    redis: RedisClient, clock: Clock
) -> None:
    replicas = [CircuitBreaker(CONFIG, redis, clock=clock) for _ in range(5)]
    await fail(replicas[0], 4)
    clock.t += 10.5
    results = await asyncio.gather(*(r.allow("p/m") for r in replicas))
    assert sum(results) == CONFIG.half_open_max_probes


async def test_falls_back_to_memory_when_redis_is_down(clock: Clock) -> None:
    from tests.conftest import make_settings

    dead = RedisClient(make_settings(redis_url="redis://127.0.0.1:1/0", redis_socket_timeout_s=0.2))
    try:
        b = CircuitBreaker(BreakerConfig(min_calls=2, failure_rate=0.5), dead, clock=clock)
        await fail(b, 2)
        b.clear_local_mirror()
        assert await b.is_open("p/m")
    finally:
        await dead.close()
