import pytest
from pydantic import SecretStr

from app.core.settings import Settings
from app.providers.registry import ProviderNotConfiguredError, ProviderRegistry


async def test_registry_enables_only_configured_providers() -> None:
    registry = ProviderRegistry.from_settings(
        Settings(env="test", anthropic_api_key=SecretStr("sk-ant-x"), mock_provider_enabled=False)
    )
    assert registry.names() == ["anthropic"]
    assert registry.get("anthropic").client.headers["x-api-key"] == "sk-ant-x"
    assert registry.get("anthropic").client.follow_redirects is False
    with pytest.raises(ProviderNotConfiguredError):
        registry.get("openai")
    await registry.aclose()


async def test_all_providers_with_optional_headers() -> None:
    registry = ProviderRegistry.from_settings(
        Settings(
            env="test",
            openai_api_key=SecretStr("sk-o"),
            openai_organization="org-1",
            openai_project="proj-1",
            anthropic_api_key=SecretStr("sk-a"),
            gemini_api_key=SecretStr("AIza-g"),
        )
    )
    assert registry.names() == ["anthropic", "gemini", "mock", "openai"]
    headers = registry.get("openai").client.headers
    assert headers["openai-organization"] == "org-1"
    assert headers["openai-project"] == "proj-1"
    assert registry.get("gemini").client.headers["x-goog-api-key"] == "AIza-g"
    await registry.aclose()


@pytest.mark.parametrize(
    ("env", "flag", "expected"),
    [("dev", None, True), ("prod", None, False), ("prod", True, True), ("dev", False, False)],
)
def test_mock_provider_default_depends_on_env(env: str, flag: bool | None, expected: bool) -> None:
    secrets = {"jwt_secret": SecretStr("j" * 40), "api_key_pepper": SecretStr("p" * 40)}
    settings = Settings(env=env, mock_provider_enabled=flag, **secrets)  # type: ignore[arg-type]
    assert settings.mock_provider_active is expected


def test_provider_keys_are_not_in_settings_repr() -> None:
    settings = Settings(env="test", openai_api_key=SecretStr("sk-very-secret"))
    assert "sk-very-secret" not in repr(settings)
