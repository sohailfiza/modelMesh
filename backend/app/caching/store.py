"""Response cache stores: exact (Redis) and semantic (Postgres + pgvector)."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.redis import RedisClient
from app.core.time import utcnow
from app.database.models import SemanticCacheEntry
from app.database.tenant_scope import tenant_session


@dataclass(frozen=True, slots=True)
class CachedResponse:
    content: str
    finish_reason: str
    model_id: uuid.UUID
    model_ref: str
    provider: str
    input_tokens: int
    output_tokens: int
    source_request_id: uuid.UUID

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "finish_reason": self.finish_reason,
            "model_id": str(self.model_id),
            "model_ref": self.model_ref,
            "provider": self.provider,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "source_request_id": str(self.source_request_id),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CachedResponse:
        return cls(
            content=d["content"],
            finish_reason=d["finish_reason"],
            model_id=uuid.UUID(d["model_id"]),
            model_ref=d["model_ref"],
            provider=d["provider"],
            input_tokens=int(d["input_tokens"]),
            output_tokens=int(d["output_tokens"]),
            source_request_id=uuid.UUID(d["source_request_id"]),
        )


class ExactCache:
    def __init__(self, redis: RedisClient) -> None:
        self._redis = redis

    def _gen_key(self, kind: str, ident: uuid.UUID) -> str:
        return self._redis.key("xcgen", kind, str(ident))

    async def generations(self, org_id: uuid.UUID, project_id: uuid.UUID) -> tuple[int, int]:
        org, proj = await self._redis.client.mget(
            [self._gen_key("o", org_id), self._gen_key("p", project_id)]
        )
        return int(org or 0), int(proj or 0)

    async def bump(self, kind: str, ident: uuid.UUID) -> int:
        return int(await self._redis.client.incr(self._gen_key(kind, ident)))

    def _key(self, ns: bytes, key: bytes) -> str:
        return self._redis.key("xc", ns.hex(), key.hex())

    async def get(self, ns: bytes, key: bytes) -> CachedResponse | None:
        raw = await self._redis.client.get(self._key(ns, key))
        return CachedResponse.from_dict(json.loads(raw)) if raw else None

    async def put(self, ns: bytes, key: bytes, value: CachedResponse, ttl_s: int) -> None:
        await self._redis.client.set(self._key(ns, key), json.dumps(value.to_dict()), ex=ttl_s)


class SemanticCache:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def lookup(
        self,
        *,
        organization_id: uuid.UUID,
        ns: bytes,
        context: bytes,
        embedding: list[float],
        embedding_model: str,
        threshold: float,
    ) -> tuple[CachedResponse, float] | None:
        e = SemanticCacheEntry
        distance = e.embedding.cosine_distance(embedding).label("distance")
        async with tenant_session(self._sessionmaker, organization_id) as session:
            row = (
                await session.execute(
                    select(e.id, e.response, distance)
                    .where(
                        e.organization_id == organization_id,
                        e.namespace == ns,
                        e.context_hash == context,
                        e.embedding_model == embedding_model,
                        e.expires_at > utcnow(),
                    )
                    .order_by(distance)
                    .limit(1)
                )
            ).first()
            if row is None:
                return None
            similarity = 1.0 - float(row.distance)
            if similarity < threshold:
                return None
            await session.execute(update(e).where(e.id == row.id).values(hit_count=e.hit_count + 1))
            await session.commit()
        return CachedResponse.from_dict(row.response), similarity

    async def store(
        self,
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        ns: bytes,
        context: bytes,
        embedding: list[float],
        embedding_model: str,
        requested_model: str,
        value: CachedResponse,
        ttl_s: int,
    ) -> None:
        async with tenant_session(self._sessionmaker, organization_id) as session:
            session.add(
                SemanticCacheEntry(
                    organization_id=organization_id,
                    project_id=project_id,
                    namespace=ns,
                    context_hash=context,
                    embedding=embedding,
                    embedding_model=embedding_model,
                    requested_model=requested_model,
                    model_id=value.model_id,
                    response=value.to_dict(),
                    source_request_id=value.source_request_id,
                    expires_at=utcnow() + timedelta(seconds=ttl_s),
                )
            )
            await session.commit()

    async def purge(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
        model_id: uuid.UUID | None = None,
    ) -> int:
        e = SemanticCacheEntry
        stmt = delete(e).where(e.organization_id == organization_id)
        if project_id is not None:
            stmt = stmt.where(e.project_id == project_id)
        if model_id is not None:
            stmt = stmt.where(e.model_id == model_id)
        async with tenant_session(self._sessionmaker, organization_id) as session:
            result = await session.execute(stmt)
            await session.commit()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def delete_expired(self, limit: int = 5000) -> int:
        e = SemanticCacheEntry
        async with self._sessionmaker() as session:
            ids = select(e.id).where(e.expires_at <= utcnow()).limit(limit).scalar_subquery()
            result = await session.execute(delete(e).where(e.id.in_(ids)))
            await session.commit()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
