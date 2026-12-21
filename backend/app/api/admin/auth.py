from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Cookie, Response, status
from sqlalchemy import select

from app.api.deps import CurrentUser, MetaDep, PlatformAdmin, RedisDep, SessionDep, SettingsDep
from app.core.errors import AuthenticationError
from app.core.settings import Settings
from app.database.models import Membership, Organization, User
from app.tenants.auth_service import AuthService, IssuedTokens
from app.tenants.rbac import Role
from app.tenants.schemas import (
    ChangePasswordRequest,
    CreateUserRequest,
    LoginRequest,
    MembershipOut,
    MeResponse,
    SignupRequest,
    TokenResponse,
    UserOut,
)

router = APIRouter(prefix="/auth", tags=["admin: auth"])
users_router = APIRouter(prefix="/users", tags=["admin: users"])

REFRESH_COOKIE = "mm_refresh"
_COOKIE_PATH = "/admin/v1/auth"


def _set_refresh_cookie(response: Response, tokens: IssuedTokens, settings: Settings) -> None:
    response.set_cookie(
        REFRESH_COOKIE,
        tokens.refresh_token,
        max_age=settings.refresh_token_ttl_s,
        path=_COOKIE_PATH,
        httponly=True,
        secure=settings.refresh_cookie_secure,
        samesite="strict",
    )


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    response: Response,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    meta: MetaDep,
) -> TokenResponse:
    tokens = await AuthService(session, redis, settings).login(body.email, body.password, meta)
    _set_refresh_cookie(response, tokens, settings)
    return TokenResponse(access_token=tokens.access_token, expires_in=tokens.expires_in)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    response: Response,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    meta: MetaDep,
    mm_refresh: Annotated[str | None, Cookie()] = None,
) -> TokenResponse:
    if not mm_refresh:
        raise AuthenticationError("Missing refresh token.", code="invalid_refresh_token")
    tokens = await AuthService(session, redis, settings).refresh(mm_refresh, meta)
    _set_refresh_cookie(response, tokens, settings)
    return TokenResponse(access_token=tokens.access_token, expires_in=tokens.expires_in)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    response: Response,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    mm_refresh: Annotated[str | None, Cookie()] = None,
) -> Response:
    if mm_refresh:
        await AuthService(session, redis, settings).logout(mm_refresh)
    response.status_code = status.HTTP_204_NO_CONTENT
    response.delete_cookie(REFRESH_COOKIE, path=_COOKIE_PATH)
    return response


@router.post("/signup", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def signup(
    body: SignupRequest, session: SessionDep, redis: RedisDep, settings: SettingsDep, meta: MetaDep
) -> User:
    return await AuthService(session, redis, settings).signup(
        email=body.email, password=body.password, display_name=body.display_name, meta=meta
    )


@router.get("/me", response_model=MeResponse)
async def me(user: CurrentUser, session: SessionDep) -> MeResponse:
    db_user = await session.get(User, user.user_id)
    assert db_user is not None
    rows = await session.execute(
        select(Organization, Membership.role)
        .join(Membership, Membership.organization_id == Organization.id)
        .where(Membership.user_id == user.user_id, Organization.deleted_at.is_(None))
        .order_by(Organization.name)
    )
    return MeResponse(
        user=UserOut.model_validate(db_user),
        memberships=[
            MembershipOut(
                organization_id=org.id,
                organization_name=org.name,
                organization_slug=org.slug,
                role=Role(role),
            )
            for org, role in rows.all()
        ],
    )


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: ChangePasswordRequest,
    user: CurrentUser,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> Response:
    await AuthService(session, redis, settings).change_password(
        user, body.current_password, body.new_password
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@users_router.post("", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: CreateUserRequest,
    admin: PlatformAdmin,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> User:
    return await AuthService(session, redis, settings).create_user(
        email=body.email,
        password=body.password,
        display_name=body.display_name,
        is_platform_admin=body.is_platform_admin,
        actor=admin.actor,
    )
