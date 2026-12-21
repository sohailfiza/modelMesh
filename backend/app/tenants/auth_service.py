"""Dashboard authentication: password login, rotating refresh tokens, access-token validation."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import timedelta

from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import Actor, RequestMeta, record_audit
from app.core.errors import (
    AuthenticationError,
    ConflictError,
    PermissionDeniedError,
    RateLimitError,
)
from app.core.ids import uuid7
from app.core.redis import RedisClient
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    password_needs_rehash,
    verify_password,
)
from app.core.settings import Settings
from app.core.time import utcnow
from app.database.models import RefreshToken, User
from app.observability.logging import get_logger
from app.observability.metrics import AUTH_FAILURES, DEPENDENCY_ERRORS
from app.tenants.principals import UserPrincipal

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    access_token: str
    expires_in: int
    refresh_token: str
    user_id: uuid.UUID


class AuthService:
    def __init__(self, session: AsyncSession, redis: RedisClient, settings: Settings) -> None:
        self.session = session
        self.redis = redis
        self.settings = settings

    # --- Login throttling ---------------------------------------------------------------

    async def _check_login_rate(self, email: str, ip: str | None) -> None:
        """Fixed one-minute window per (email, ip). Fails open if Redis is unavailable."""
        digest = hashlib.sha256(f"{email}|{ip}".encode()).hexdigest()[:32]
        key = self.redis.key("login", digest)
        try:
            pipe = self.redis.client.pipeline(transaction=True)
            pipe.incr(key)
            pipe.expire(key, 60, nx=True)
            count, _ = await pipe.execute()
        except RedisError:
            DEPENDENCY_ERRORS.labels("redis", "login_rate").inc()
            log.warning("login_rate_limit_unavailable")
            return
        if int(count) > self.settings.login_max_attempts_per_minute:
            AUTH_FAILURES.labels("password", "throttled").inc()
            raise RateLimitError(
                "Too many login attempts. Try again in a minute.",
                code="login_throttled",
                retry_after_s=60,
            )

    # --- Token issuance -----------------------------------------------------------------

    def _access_token(self, user_id: uuid.UUID) -> tuple[str, int]:
        return create_access_token(
            user_id=user_id,
            secret=self.settings.jwt_secret.get_secret_value(),
            issuer=self.settings.jwt_issuer,
            ttl_s=self.settings.jwt_access_ttl_s,
        )

    def _new_refresh_token(
        self, user_id: uuid.UUID, family_id: uuid.UUID, meta: RequestMeta
    ) -> tuple[RefreshToken, str]:
        raw = generate_refresh_token()
        row = RefreshToken(
            id=uuid7(),
            user_id=user_id,
            family_id=family_id,
            token_hash=hash_refresh_token(raw),
            expires_at=utcnow() + timedelta(seconds=self.settings.refresh_token_ttl_s),
            created_ip=meta.ip,
            user_agent=meta.user_agent,
        )
        self.session.add(row)
        return row, raw

    # --- Use cases ----------------------------------------------------------------------

    async def login(self, email: str, password: str, meta: RequestMeta) -> IssuedTokens:
        email = email.lower()
        await self._check_login_rate(email, meta.ip)
        user = await self.session.scalar(select(User).where(User.email == email))
        if not verify_password(password, user.password_hash if user else None) or user is None:
            AUTH_FAILURES.labels("password", "bad_credentials").inc()
            raise AuthenticationError("Invalid email or password.", code="invalid_credentials")
        if user.deactivated_at is not None:
            AUTH_FAILURES.labels("password", "deactivated").inc()
            raise AuthenticationError("Invalid email or password.", code="invalid_credentials")

        if password_needs_rehash(user.password_hash):
            user.password_hash = hash_password(password)
        user.last_login_at = utcnow()
        _, raw_refresh = self._new_refresh_token(user.id, uuid7(), meta)
        record_audit(
            self.session,
            actor=Actor(type="user", id=user.id, meta=meta),
            action="auth.login",
            organization_id=None,
            target_type="user",
            target_id=user.id,
        )
        await self.session.commit()
        access, ttl = self._access_token(user.id)
        return IssuedTokens(access, ttl, raw_refresh, user.id)

    async def refresh(self, raw_token: str, meta: RequestMeta) -> IssuedTokens:
        token = await self.session.scalar(
            select(RefreshToken)
            .where(RefreshToken.token_hash == hash_refresh_token(raw_token))
            .with_for_update()
        )
        if token is None:
            AUTH_FAILURES.labels("refresh", "unknown").inc()
            raise AuthenticationError("Invalid refresh token.", code="invalid_refresh_token")
        now = utcnow()
        if token.revoked_at is not None:
            # A rotated-away token was presented again: assume theft and revoke the family.
            await self.session.execute(
                update(RefreshToken)
                .where(RefreshToken.family_id == token.family_id, RefreshToken.revoked_at.is_(None))
                .values(revoked_at=now)
            )
            record_audit(
                self.session,
                actor=Actor(type="user", id=token.user_id, meta=meta),
                action="auth.refresh_token_reuse",
                organization_id=None,
                target_type="refresh_token_family",
                target_id=token.family_id,
            )
            await self.session.commit()
            AUTH_FAILURES.labels("refresh", "reuse").inc()
            log.warning("refresh_token_reuse_detected", user_id=str(token.user_id))
            raise AuthenticationError("Invalid refresh token.", code="invalid_refresh_token")
        if token.expires_at <= now:
            AUTH_FAILURES.labels("refresh", "expired").inc()
            raise AuthenticationError("Refresh token expired.", code="invalid_refresh_token")

        user = await self.session.get(User, token.user_id)
        if user is None or user.deactivated_at is not None:
            raise AuthenticationError("Invalid refresh token.", code="invalid_refresh_token")

        new_row, raw_new = self._new_refresh_token(user.id, token.family_id, meta)
        token.revoked_at = now
        token.replaced_by_id = new_row.id
        await self.session.commit()
        access, ttl = self._access_token(user.id)
        return IssuedTokens(access, ttl, raw_new, user.id)

    async def logout(self, raw_token: str) -> None:
        await self.session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.token_hash == hash_refresh_token(raw_token),
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=utcnow())
        )
        await self.session.commit()

    async def authenticate_access_token(self, token: str, meta: RequestMeta) -> UserPrincipal:
        secrets_ = [self.settings.jwt_secret.get_secret_value()]
        if self.settings.jwt_previous_secret is not None:
            secrets_.append(self.settings.jwt_previous_secret.get_secret_value())
        user_id = decode_access_token(token, secrets_=secrets_, issuer=self.settings.jwt_issuer)
        user = await self.session.get(User, user_id)
        if user is None or user.deactivated_at is not None:
            AUTH_FAILURES.labels("jwt", "inactive_user").inc()
            raise AuthenticationError("Invalid access token.", code="invalid_token")
        return UserPrincipal(
            user_id=user.id,
            email=user.email,
            is_platform_admin=user.is_platform_admin,
            meta=meta,
        )

    # --- Account management -------------------------------------------------------------

    async def create_user(
        self,
        *,
        email: str,
        password: str,
        display_name: str | None,
        is_platform_admin: bool,
        actor: Actor,
    ) -> User:
        email = email.lower()
        if await self.session.scalar(select(User.id).where(User.email == email)) is not None:
            raise ConflictError("A user with this email already exists.", code="email_taken")
        user = User(
            id=uuid7(),
            email=email,
            password_hash=hash_password(password),
            display_name=display_name,
            is_platform_admin=is_platform_admin,
        )
        self.session.add(user)
        await self.session.flush()
        record_audit(
            self.session,
            actor=actor,
            action="user.create",
            organization_id=None,
            target_type="user",
            target_id=user.id,
            changes={"email": email, "is_platform_admin": is_platform_admin},
        )
        await self.session.commit()
        return user

    async def signup(
        self, *, email: str, password: str, display_name: str | None, meta: RequestMeta
    ) -> User:
        if not self.settings.allow_signup:
            raise PermissionDeniedError("Self-service signup is disabled.", code="signup_disabled")
        return await self.create_user(
            email=email,
            password=password,
            display_name=display_name,
            is_platform_admin=False,
            actor=Actor(type="system", id=None, meta=meta),
        )

    async def change_password(
        self, principal: UserPrincipal, current_password: str, new_password: str
    ) -> None:
        user = await self.session.get(User, principal.user_id)
        if user is None or not verify_password(current_password, user.password_hash):
            raise AuthenticationError("Current password is incorrect.", code="invalid_credentials")
        user.password_hash = hash_password(new_password)
        # Changing the password ends every other session.
        await self.session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )
        record_audit(
            self.session,
            actor=principal.actor,
            action="user.change_password",
            organization_id=None,
            target_type="user",
            target_id=user.id,
        )
        await self.session.commit()
