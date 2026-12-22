"""API key lifecycle (create, list, revoke) and gateway authentication (ADR-0007)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import orjson
from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit
from app.core.errors import AuthenticationError, InvalidRequestError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import Page, decode_cursor, encode_cursor
from app.core.redis import RedisClient
from app.core.security import (
    CURRENT_KEY_HASH_VERSION,
    constant_time_equals,
    generate_api_key,
    hash_api_key,
    parse_api_key,
)
from app.core.settings import Settings
from app.core.time import utcnow
from app.database.models import ApiKey, Organization, Project
from app.observability.logging import get_logger
from app.observability.metrics import AUTH_FAILURES, DEPENDENCY_ERRORS
from app.tenants.organizations import require_role
from app.tenants.principals import ApiKeyPrincipal, OrgAccess
from app.tenants.rbac import DEFAULT_API_KEY_SCOPES, Role
from app.tenants.schemas import ApiKeyCreate, ApiKeyCreated, ApiKeyOut

log = get_logger(__name__)


def _auth_cache_key(redis: RedisClient, key_hash: bytes) -> str:
    return redis.key("auth", "key", key_hash.hex())


class ApiKeyService:
    def __init__(self, session: AsyncSession, redis: RedisClient, settings: Settings) -> None:
        self.session = session
        self.redis = redis
        self.settings = settings

    async def _project(self, access: OrgAccess, project_id: uuid.UUID) -> Project:
        project = await self.session.scalar(
            select(Project).where(
                Project.id == project_id, Project.organization_id == access.organization_id
            )
        )
        if project is None:
            raise NotFoundError("Project not found.")
        return project

    async def list(
        self, access: OrgAccess, project_id: uuid.UUID, *, limit: int, cursor: str | None
    ) -> Page[ApiKeyOut]:
        require_role(access, Role.DEVELOPER)
        await self._project(access, project_id)
        stmt = select(ApiKey).where(
            ApiKey.organization_id == access.organization_id, ApiKey.project_id == project_id
        )
        after = decode_cursor(cursor)
        if after is not None:
            stmt = stmt.where(ApiKey.id < after)
        rows = list(await self.session.scalars(stmt.order_by(ApiKey.id.desc()).limit(limit + 1)))
        next_cursor = encode_cursor(rows[limit - 1].id) if len(rows) > limit else None
        return Page(
            data=[ApiKeyOut.model_validate(k) for k in rows[:limit]], next_cursor=next_cursor
        )

    async def create(
        self, access: OrgAccess, project_id: uuid.UUID, body: ApiKeyCreate
    ) -> ApiKeyCreated:
        require_role(access, Role.DEVELOPER)
        project = await self._project(access, project_id)
        if project.archived_at is not None:
            raise InvalidRequestError(
                "Cannot create keys for an archived project.", code="project_archived"
            )
        if body.expires_at is not None and body.expires_at <= utcnow():
            raise InvalidRequestError("expires_at must be in the future.", param="expires_at")
        scopes = sorted({s.value for s in (body.scopes or DEFAULT_API_KEY_SCOPES)})
        generated = generate_api_key(self.settings.api_key_env_label)
        key = ApiKey(
            id=uuid7(),
            organization_id=access.organization_id,
            project_id=project.id,
            name=body.name,
            prefix=generated.prefix,
            key_hash=hash_api_key(
                generated.plaintext, self.settings.api_key_pepper.get_secret_value()
            ),
            key_hash_version=CURRENT_KEY_HASH_VERSION,
            scopes=scopes,
            expires_at=body.expires_at,
            created_by=access.principal.user_id,
        )
        self.session.add(key)
        record_audit(
            self.session,
            actor=access.actor,
            action="api_key.create",
            organization_id=access.organization_id,
            target_type="api_key",
            target_id=key.id,
            changes={
                "name": key.name,
                "prefix": key.prefix,
                "scopes": scopes,
                "project_id": str(project.id),
            },
        )
        await self.session.commit()
        await self.session.refresh(key)
        return ApiKeyCreated.model_validate(
            {**ApiKeyOut.model_validate(key).model_dump(), "key": generated.plaintext}
        )

    async def revoke(
        self, access: OrgAccess, project_id: uuid.UUID, key_id: uuid.UUID
    ) -> ApiKeyOut:
        require_role(access, Role.DEVELOPER)
        key = await self.session.scalar(
            select(ApiKey).where(
                ApiKey.id == key_id,
                ApiKey.project_id == project_id,
                ApiKey.organization_id == access.organization_id,
            )
        )
        if key is None:
            raise NotFoundError("API key not found.")
        if key.revoked_at is None:
            key.revoked_at = utcnow()
            record_audit(
                self.session,
                actor=access.actor,
                action="api_key.revoke",
                organization_id=access.organization_id,
                target_type="api_key",
                target_id=key.id,
                changes={"prefix": key.prefix},
            )
            await self.session.commit()
            await self._invalidate_cache(key.key_hash)
        return ApiKeyOut.model_validate(key)

    async def _invalidate_cache(self, key_hash: bytes) -> None:
        try:
            await self.redis.client.delete(_auth_cache_key(self.redis, key_hash))
        except RedisError:
            # The cached entry expires within api_key_auth_cache_ttl_s; record the gap.
            DEPENDENCY_ERRORS.labels("redis", "auth_cache_invalidate").inc()
            log.error("api_key_cache_invalidation_failed")


@dataclass(frozen=True, slots=True)
class _CachedKey:
    api_key_id: str
    organization_id: str
    project_id: str
    scopes: list[str]
    expires_at: float | None


class ApiKeyAuthenticator:
    """Resolves a raw API key to an ``ApiKeyPrincipal``.

    Lookups are cached in Redis by HMAC for ``api_key_auth_cache_ttl_s`` seconds. Revocation
    deletes the cache entry; archiving a project or deleting an org takes effect within the TTL.
    """

    def __init__(self, session: AsyncSession, redis: RedisClient, settings: Settings) -> None:
        self.session = session
        self.redis = redis
        self.settings = settings

    async def authenticate(self, raw_key: str) -> ApiKeyPrincipal:
        prefix = parse_api_key(raw_key)
        if prefix is None:
            AUTH_FAILURES.labels("api_key", "malformed").inc()
            raise AuthenticationError("Invalid API key.", code="invalid_api_key")
        key_hash = hash_api_key(raw_key, self.settings.api_key_pepper.get_secret_value())
        cache_key = _auth_cache_key(self.redis, key_hash)

        cached = await self._cache_get(cache_key)
        if cached is not None:
            if cached.expires_at is not None and cached.expires_at <= utcnow().timestamp():
                AUTH_FAILURES.labels("api_key", "expired").inc()
                raise AuthenticationError("API key expired.", code="api_key_expired")
            key_id = uuid.UUID(cached.api_key_id)
            principal = ApiKeyPrincipal(
                api_key_id=key_id,
                organization_id=uuid.UUID(cached.organization_id),
                project_id=uuid.UUID(cached.project_id),
                scopes=frozenset(cached.scopes),
            )
            await self._touch_last_used(key_id)
            return principal

        row = (
            await self.session.execute(
                select(ApiKey, Project.archived_at, Organization.deleted_at)
                .join(Project, Project.id == ApiKey.project_id)
                .join(Organization, Organization.id == ApiKey.organization_id)
                .where(ApiKey.prefix == prefix)
            )
        ).first()
        if row is None or not constant_time_equals(row[0].key_hash, key_hash):
            AUTH_FAILURES.labels("api_key", "unknown").inc()
            raise AuthenticationError("Invalid API key.", code="invalid_api_key")
        key, project_archived_at, org_deleted_at = row
        if key.revoked_at is not None:
            AUTH_FAILURES.labels("api_key", "revoked").inc()
            raise AuthenticationError("API key has been revoked.", code="api_key_revoked")
        if key.expires_at is not None and key.expires_at <= utcnow():
            AUTH_FAILURES.labels("api_key", "expired").inc()
            raise AuthenticationError("API key expired.", code="api_key_expired")
        if project_archived_at is not None or org_deleted_at is not None:
            AUTH_FAILURES.labels("api_key", "inactive_tenant").inc()
            raise AuthenticationError("API key's project is not active.", code="project_inactive")

        principal = ApiKeyPrincipal(
            api_key_id=key.id,
            organization_id=key.organization_id,
            project_id=key.project_id,
            scopes=frozenset(key.scopes),
        )
        await self._cache_set(
            cache_key,
            _CachedKey(
                api_key_id=str(key.id),
                organization_id=str(key.organization_id),
                project_id=str(key.project_id),
                scopes=list(key.scopes),
                expires_at=key.expires_at.timestamp() if key.expires_at else None,
            ),
        )
        await self._touch_last_used(key.id)
        return principal

    async def _cache_get(self, cache_key: str) -> _CachedKey | None:
        if self.settings.api_key_auth_cache_ttl_s == 0:
            return None
        try:
            raw = await self.redis.client.get(cache_key)
        except RedisError:
            DEPENDENCY_ERRORS.labels("redis", "auth_cache_get").inc()
            return None
        return _CachedKey(**orjson.loads(raw)) if raw else None

    async def _cache_set(self, cache_key: str, value: _CachedKey) -> None:
        if self.settings.api_key_auth_cache_ttl_s == 0:
            return
        try:
            await self.redis.client.set(
                cache_key,
                orjson.dumps(value),  # orjson serializes dataclasses natively
                ex=self.settings.api_key_auth_cache_ttl_s,
            )
        except RedisError:
            DEPENDENCY_ERRORS.labels("redis", "auth_cache_set").inc()

    async def _touch_last_used(self, api_key_id: uuid.UUID) -> None:
        """Update ``last_used_at`` at most once per minute per key (Redis-throttled)."""
        try:
            first = await self.redis.client.set(
                self.redis.key("auth", "touch", str(api_key_id)), b"1", ex=60, nx=True
            )
        except RedisError:
            return
        if first:
            await self.session.execute(
                update(ApiKey).where(ApiKey.id == api_key_id).values(last_used_at=utcnow())
            )
            await self.session.commit()
