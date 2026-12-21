import time
import uuid

import pytest
from pydantic import SecretStr, ValidationError

from app.core.errors import InvalidRequestError
from app.core.ids import sanitize_client_request_id, uuid7
from app.core.pagination import decode_cursor, encode_cursor
from app.core.settings import Settings
from app.tenants.rbac import Role
from app.tenants.slugs import SLUG_RE, slugify


def test_uuid7_version_and_variant() -> None:
    value = uuid7()
    assert value.version == 7
    assert value.variant == uuid.RFC_4122


def test_uuid7_is_time_ordered_across_milliseconds() -> None:
    first = uuid7()
    time.sleep(0.002)
    second = uuid7()
    assert first < second


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("abc-123_x.y", "abc-123_x.y"),
        ("a" * 65, None),
        ("bad value", None),
        ("", None),
        (None, None),
    ],
)
def test_sanitize_client_request_id(value: str | None, expected: str | None) -> None:
    assert sanitize_client_request_id(value) == expected


def test_cursor_roundtrip() -> None:
    value = uuid7()
    assert decode_cursor(encode_cursor(value)) == value
    assert decode_cursor(None) is None


def test_invalid_cursor_raises_invalid_request() -> None:
    with pytest.raises(InvalidRequestError):
        decode_cursor("!!!not-base64!!!")


def test_role_ordering() -> None:
    assert Role.OWNER.at_least(Role.ADMIN)
    assert Role.ADMIN.at_least(Role.ADMIN)
    assert not Role.DEVELOPER.at_least(Role.ADMIN)
    assert not Role.VIEWER.at_least(Role.DEVELOPER)


@pytest.mark.parametrize(
    ("name", "expected"),
    [("Acme Inc", "acme-inc"), ("  Ünïcödé  Café ", "unicode-cafe"), ("a--b__c", "a-b-c")],
)
def test_slugify(name: str, expected: str) -> None:
    assert slugify(name) == expected


def test_slugify_never_returns_invalid_slug() -> None:
    for name in ["!!!", "x" * 100, "-a-", "日本語"]:
        assert SLUG_RE.match(slugify(name)), name


def test_prod_settings_reject_default_secrets() -> None:
    with pytest.raises(ValidationError):
        Settings(env="prod")


def test_prod_settings_reject_short_secrets() -> None:
    with pytest.raises(ValidationError):
        Settings(env="prod", jwt_secret=SecretStr("short"), api_key_pepper=SecretStr("p" * 40))


def test_prod_settings_accept_strong_secrets() -> None:
    settings = Settings(
        env="prod", jwt_secret=SecretStr("j" * 40), api_key_pepper=SecretStr("p" * 40)
    )
    assert settings.env == "prod"
    assert "jjjj" not in repr(settings)


def test_empty_env_vars_mean_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.settings import Settings

    monkeypatch.setenv("MOCK_PROVIDER_ENABLED", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    settings = Settings(env="test")
    assert settings.mock_provider_enabled is None
    assert settings.openai_api_key is None
