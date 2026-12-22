"""Redis client wrapper with a key prefix, so several deployments (or tests) can share a server."""

from __future__ import annotations

from redis.asyncio import Redis

from app.core.settings import Settings
from app.observability.tracing import instrument_redis


class RedisClient:
    def __init__(self, settings: Settings) -> None:
        self.prefix = settings.redis_key_prefix
        self.client: Redis = Redis.from_url(
            settings.redis_url,
            socket_timeout=settings.redis_socket_timeout_s,
            socket_connect_timeout=settings.redis_socket_timeout_s,
            decode_responses=False,
            health_check_interval=30,
        )
        instrument_redis(self.client)

    def key(self, *parts: str) -> str:
        return self.prefix + ":".join(parts)

    async def ping(self) -> None:
        await self.client.ping()

    async def close(self) -> None:
        await self.client.aclose()
