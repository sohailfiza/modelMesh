import time
import uuid

import jwt
import pytest

from app.core.errors import AuthenticationError
from app.core.security import (
    constant_time_equals,
    create_access_token,
    decode_access_token,
    generate_api_key,
    hash_api_key,
    hash_password,
    hash_refresh_token,
    parse_api_key,
    verify_password,
)

SECRET = "s" * 40


def test_password_hash_roundtrip() -> None:
    hashed = hash_password("correct horse battery")
    assert hashed.startswith("$argon2id$")
    assert verify_password("correct horse battery", hashed)
    assert not verify_password("wrong", hashed)


def test_verify_password_with_missing_user_is_false() -> None:
    assert not verify_password("anything", None)


def test_verify_password_with_garbage_hash_is_false() -> None:
    assert not verify_password("anything", "not-a-hash")


def test_api_key_format_and_parse() -> None:
    key = generate_api_key("live")
    assert key.plaintext.startswith(f"mm_live_{key.prefix}_")
    assert parse_api_key(key.plaintext) == key.prefix
    assert len(key.plaintext) == len("mm_live_") + 8 + 1 + 43


def test_api_keys_are_unique() -> None:
    keys = {generate_api_key("test").plaintext for _ in range(200)}
    assert len(keys) == 200


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "mm_live_short_x",
        "sk-abc",
        "mm_prod_ABCDEFGH_" + "a" * 43,
        "mm_live_ABCDEFGH_" + "!" * 43,
    ],
)
def test_parse_api_key_rejects_malformed(raw: str) -> None:
    assert parse_api_key(raw) is None


def test_api_key_hash_depends_on_pepper() -> None:
    key = generate_api_key("live").plaintext
    h1, h2 = hash_api_key(key, "pepper-1"), hash_api_key(key, "pepper-2")
    assert len(h1) == 32
    assert h1 != h2
    assert constant_time_equals(h1, hash_api_key(key, "pepper-1"))


def test_refresh_token_hash_is_stable() -> None:
    assert hash_refresh_token("abc") == hash_refresh_token("abc")
    assert hash_refresh_token("abc") != hash_refresh_token("abd")


def test_access_token_roundtrip() -> None:
    user_id = uuid.uuid4()
    token, ttl = create_access_token(user_id=user_id, secret=SECRET, issuer="mm", ttl_s=60)
    assert ttl == 60
    assert decode_access_token(token, secrets_=[SECRET], issuer="mm") == user_id


def test_access_token_accepts_previous_secret_during_rotation() -> None:
    user_id = uuid.uuid4()
    token, _ = create_access_token(user_id=user_id, secret="old" * 12, issuer="mm", ttl_s=60)
    assert decode_access_token(token, secrets_=[SECRET, "old" * 12], issuer="mm") == user_id


def test_access_token_wrong_secret_or_issuer_rejected() -> None:
    token, _ = create_access_token(user_id=uuid.uuid4(), secret=SECRET, issuer="mm", ttl_s=60)
    with pytest.raises(AuthenticationError):
        decode_access_token(token, secrets_=["x" * 40], issuer="mm")
    with pytest.raises(AuthenticationError):
        decode_access_token(token, secrets_=[SECRET], issuer="other")


def test_expired_access_token_has_specific_code() -> None:
    now = int(time.time())
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "iss": "mm", "iat": now - 120, "exp": now - 60, "typ": "access"},
        SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AuthenticationError) as exc:
        decode_access_token(token, secrets_=[SECRET], issuer="mm")
    assert exc.value.code == "token_expired"


def test_non_access_token_type_rejected() -> None:
    now = int(time.time())
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "iss": "mm", "iat": now, "exp": now + 60, "typ": "refresh"},
        SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AuthenticationError):
        decode_access_token(token, secrets_=[SECRET], issuer="mm")


def test_alg_none_token_rejected() -> None:
    now = int(time.time())
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "iss": "mm", "iat": now, "exp": now + 60, "typ": "access"},
        key=None,
        algorithm="none",
    )
    with pytest.raises(AuthenticationError):
        decode_access_token(token, secrets_=[SECRET], issuer="mm")
