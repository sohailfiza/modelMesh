"""Security primitives: password hashing, JWTs, API keys and refresh tokens.

See ADR-0007 for the API key format and hashing rationale.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import string
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.errors import AuthenticationError
from app.core.time import utcnow

_BASE62 = string.ascii_letters + string.digits
_password_hasher = PasswordHasher()
# Used to equalize timing when the user does not exist (prevents user enumeration by timing).
_DUMMY_HASH = _password_hasher.hash(secrets.token_urlsafe(16))

# --- Passwords ------------------------------------------------------------------------------


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    """Constant-ish time verification. Pass ``None`` when the user does not exist."""
    try:
        return _password_hasher.verify(password_hash or _DUMMY_HASH, password) and (
            password_hash is not None
        )
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    return _password_hasher.check_needs_rehash(password_hash)


# --- JWT access tokens ----------------------------------------------------------------------

_JWT_ALG = "HS256"


def create_access_token(
    *, user_id: uuid.UUID, secret: str, issuer: str, ttl_s: int
) -> tuple[str, int]:
    now = utcnow()
    claims = {
        "sub": str(user_id),
        "iss": issuer,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl_s)).timestamp()),
        "jti": secrets.token_hex(8),
        "typ": "access",
    }
    return jwt.encode(claims, secret, algorithm=_JWT_ALG), ttl_s


def decode_access_token(token: str, *, secrets_: list[str], issuer: str) -> uuid.UUID:
    """Validate a token against the current and (optionally) previous signing secret."""
    last_error: Exception | None = None
    for secret in secrets_:
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                secret,
                algorithms=[_JWT_ALG],
                issuer=issuer,
                options={"require": ["exp", "iat", "sub", "iss"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthenticationError("Access token expired.", code="token_expired") from exc
        except jwt.InvalidTokenError as exc:
            last_error = exc
            continue
        if claims.get("typ") != "access":
            raise AuthenticationError("Invalid access token.", code="invalid_token")
        try:
            return uuid.UUID(claims["sub"])
        except ValueError as exc:
            raise AuthenticationError("Invalid access token.", code="invalid_token") from exc
    raise AuthenticationError("Invalid access token.", code="invalid_token") from last_error


# --- Refresh tokens -------------------------------------------------------------------------


def generate_refresh_token() -> str:
    return secrets.token_urlsafe(48)


def hash_refresh_token(token: str) -> bytes:
    # Refresh tokens are 384-bit random values, so a fast hash is sufficient.
    return hashlib.sha256(token.encode()).digest()


# --- API keys -------------------------------------------------------------------------------

API_KEY_PREFIX_LEN = 8
_API_KEY_SECRET_BYTES = 32
_API_KEY_RE = re.compile(r"^mm_(live|test)_([A-Za-z0-9]{8})_([A-Za-z0-9]{40,50})$")
CURRENT_KEY_HASH_VERSION = 1


def _base62(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = []
    while n:
        n, rem = divmod(n, 62)
        out.append(_BASE62[rem])
    return "".join(reversed(out)).rjust(43, "0")


@dataclass(frozen=True, slots=True)
class GeneratedApiKey:
    plaintext: str
    prefix: str


def generate_api_key(env_label: str) -> GeneratedApiKey:
    prefix = "".join(secrets.choice(_BASE62) for _ in range(API_KEY_PREFIX_LEN))
    secret = _base62(secrets.token_bytes(_API_KEY_SECRET_BYTES))
    return GeneratedApiKey(plaintext=f"mm_{env_label}_{prefix}_{secret}", prefix=prefix)


def parse_api_key(raw: str) -> str | None:
    """Return the key's lookup prefix if ``raw`` is well-formed, else None."""
    match = _API_KEY_RE.match(raw)
    return match.group(2) if match else None


def hash_api_key(raw: str, pepper: str) -> bytes:
    return hmac.new(pepper.encode(), raw.encode(), hashlib.sha256).digest()


def constant_time_equals(a: bytes, b: bytes) -> bool:
    return hmac.compare_digest(a, b)
