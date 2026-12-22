"""``Idempotency-Key`` support for non-streaming requests (LLD §5.3).

The first request with a key claims it (``SET NX``, 10 min lock). Concurrent duplicates get
409. When the request succeeds, the response is stored for 24 h and replayed for duplicates with
``X-ModelMesh-Idempotent-Replay: true``; replays create no new usage. Failed requests release the
key so the client can retry. Reusing a key with a different body is rejected (422).

If Redis is unavailable the guarantee cannot be kept, so requests that carry a key are refused
with 503 rather than silently executed twice.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from redis.exceptions import RedisError

from app.core.errors import AppError, ConflictError, ServiceUnavailableError
from app.core.redis import RedisClient
from app.observability.metrics import DEPENDENCY_ERRORS

MAX_KEY_LENGTH = 255


class IdempotencyKeyReusedError(AppError):
    status_code = 422
    error_type = "invalid_request_error"
    default_code = "idempotency_key_reused"
    default_message = "This Idempotency-Key was already used with a different request body."


@dataclass(frozen=True, slots=True)
class StoredResponse:
    status_code: int
    body: dict[str, Any]
    headers: dict[str, str]


def fingerprint(body: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


class IdempotencyStore:
    def __init__(self, redis: RedisClient, *, lock_ttl_s: int, ttl_s: int) -> None:
        self._redis = redis
        self._lock_ttl_s = lock_ttl_s
        self._ttl_s = ttl_s

    def _key(self, org_id: uuid.UUID, key: str) -> str:
        digest = hashlib.sha256(key.encode()).hexdigest()  # keys are client-chosen: hash them
        return self._redis.key("idem", str(org_id), digest)

    async def begin(self, org_id: uuid.UUID, key: str, fp: str) -> StoredResponse | None:
        rkey = self._key(org_id, key)
        marker = json.dumps({"state": "in_progress", "fp": fp})
        try:
            claimed = await self._redis.client.set(rkey, marker, nx=True, ex=self._lock_ttl_s)
            if claimed:
                return None
            raw = await self._redis.client.get(rkey)
        except RedisError as exc:
            raise self._unavailable(exc) from exc
        if raw is None:  # expired between SET and GET; treat as a concurrent request
            raise ConflictError(
                "A request with this Idempotency-Key is in progress.",
                code="idempotency_in_progress",
            )
        stored = json.loads(raw)
        if stored.get("fp") != fp:
            raise IdempotencyKeyReusedError()
        if stored["state"] == "in_progress":
            raise ConflictError(
                "A request with this Idempotency-Key is in progress.",
                code="idempotency_in_progress",
                retry_after_s=1,
            )
        return StoredResponse(stored["status"], stored["body"], stored["headers"])

    async def complete(
        self, org_id: uuid.UUID, key: str, fp: str, response: StoredResponse
    ) -> None:
        value = json.dumps(
            {
                "state": "done",
                "fp": fp,
                "status": response.status_code,
                "body": response.body,
                "headers": response.headers,
            }
        )
        try:
            await self._redis.client.set(self._key(org_id, key), value, ex=self._ttl_s)
        except RedisError:
            DEPENDENCY_ERRORS.labels("redis", "idempotency_store").inc()  # already answered

    async def release(self, org_id: uuid.UUID, key: str) -> None:
        try:
            await self._redis.client.delete(self._key(org_id, key))
        except RedisError:
            DEPENDENCY_ERRORS.labels("redis", "idempotency_release").inc()  # lock expires

    @staticmethod
    def _unavailable(exc: Exception) -> AppError:
        DEPENDENCY_ERRORS.labels("redis", "idempotency_begin").inc()
        return ServiceUnavailableError(
            "Idempotency is temporarily unavailable; retry without the Idempotency-Key header "
            "or try again later.",
            code="idempotency_unavailable",
        )
