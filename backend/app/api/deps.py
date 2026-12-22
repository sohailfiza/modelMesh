"""FastAPI dependencies: infrastructure handles, request metadata, and auth contexts."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import Depends, Path, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import RequestMeta
from app.core.errors import AuthenticationError, PermissionDeniedError
from app.core.redis import RedisClient
from app.core.settings import Settings
from app.database.session import Database
from app.database.tenant_scope import scope_session
from app.tenants.api_keys import ApiKeyAuthenticator
from app.tenants.auth_service import AuthService
from app.tenants.organizations import OrganizationService
from app.tenants.principals import ApiKeyPrincipal, OrgAccess, UserPrincipal
from app.tenants.rbac import ApiKeyScope, Role

_bearer = HTTPBearer(auto_error=False)


async def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


async def get_database(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


async def get_redis(request: Request) -> RedisClient:
    redis: RedisClient = request.app.state.redis
    return redis


async def get_session(
    db: Annotated[Database, Depends(get_database)],
) -> AsyncIterator[AsyncSession]:
    async with db.sessionmaker() as session:
        yield session


async def get_request_meta(request: Request) -> RequestMeta:
    state = request.scope.get("state", {})
    return RequestMeta(
        request_id=state.get("request_id"),
        ip=state.get("client_ip"),
        user_agent=state.get("user_agent") or None,
    )


SettingsDep = Annotated[Settings, Depends(get_settings)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
RedisDep = Annotated[RedisClient, Depends(get_redis)]
MetaDep = Annotated[RequestMeta, Depends(get_request_meta)]
BearerDep = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


async def get_current_user(
    credentials: BearerDep,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    meta: MetaDep,
) -> UserPrincipal:
    if credentials is None:
        raise AuthenticationError("Missing bearer token.", code="missing_token")
    return await AuthService(session, redis, settings).authenticate_access_token(
        credentials.credentials, meta
    )


CurrentUser = Annotated[UserPrincipal, Depends(get_current_user)]


async def require_platform_admin(user: CurrentUser) -> UserPrincipal:
    if not user.is_platform_admin:
        raise PermissionDeniedError("Platform admin role required.", code="platform_admin_required")
    return user


PlatformAdmin = Annotated[UserPrincipal, Depends(require_platform_admin)]


async def get_org_access(
    org_id: Annotated[uuid.UUID, Path()], user: CurrentUser, session: SessionDep
) -> OrgAccess:
    access = await OrganizationService(session).resolve_access(user, org_id)
    # Row-level security from here on: the rest of this request's session sees only this org.
    await scope_session(session, org_id)
    return access


OrgAccessDep = Annotated[OrgAccess, Depends(get_org_access)]


def require_org_role(minimum: Role) -> Any:
    """Dependency factory for routes that need a minimum org role.

    Services also check roles (defense in depth); this rejects early and documents intent.
    """

    async def _dep(access: OrgAccessDep) -> OrgAccess:
        if not access.role.at_least(minimum):
            raise PermissionDeniedError(f"Requires the {minimum.value} role or higher.")
        return access

    return Depends(_dep)


async def get_api_key_principal(
    credentials: BearerDep, session: SessionDep, redis: RedisDep, settings: SettingsDep
) -> ApiKeyPrincipal:
    if credentials is None:
        raise AuthenticationError("Missing API key.", code="missing_api_key")
    return await ApiKeyAuthenticator(session, redis, settings).authenticate(credentials.credentials)


ApiKeyDep = Annotated[ApiKeyPrincipal, Depends(get_api_key_principal)]


def require_scope(scope: ApiKeyScope) -> Any:
    async def _dep(principal: ApiKeyDep) -> ApiKeyPrincipal:
        if not principal.has_scope(scope):
            raise PermissionDeniedError(
                f"API key lacks the '{scope.value}' scope.", code="scope_missing"
            )
        return principal

    return Depends(_dep)
