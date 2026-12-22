"""Builds and holds provider adapters (dependency injection root for providers)."""

from __future__ import annotations

from collections.abc import Iterable

import httpx

from app.core.errors import ServiceUnavailableError
from app.core.settings import Settings
from app.observability.logging import get_logger
from app.observability.tracing import instrument_http_client
from app.providers.anthropic import AnthropicProvider
from app.providers.base import BaseLLMProvider, ProviderConfig
from app.providers.gemini import GeminiProvider
from app.providers.http import ProviderTimeout, build_client
from app.providers.mock import MockProvider
from app.providers.openai import OpenAIProvider

log = get_logger(__name__)


class ProviderNotConfiguredError(ServiceUnavailableError):
    default_code = "provider_not_configured"
    default_message = "The requested provider is not configured."


def default_timeout(settings: Settings) -> ProviderTimeout:
    return ProviderTimeout(
        connect=settings.provider_connect_timeout_s,
        read=settings.provider_read_timeout_s,
        write=settings.provider_write_timeout_s,
        pool=settings.provider_pool_timeout_s,
    )


class ProviderRegistry:
    def __init__(self, providers: Iterable[BaseLLMProvider]) -> None:
        self._providers = {p.name: p for p in providers}

    @classmethod
    def from_settings(cls, settings: Settings) -> ProviderRegistry:
        timeout = default_timeout(settings)

        def client(base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
            c = build_client(
                base_url=base_url,
                headers=headers,
                timeout=timeout,
                max_connections=settings.provider_max_connections,
                max_keepalive=settings.provider_max_keepalive_connections,
            )
            instrument_http_client(c)
            return c

        providers: list[BaseLLMProvider] = []
        if settings.openai_api_key is not None:
            headers = {"Authorization": f"Bearer {settings.openai_api_key.get_secret_value()}"}
            if settings.openai_organization:
                headers["OpenAI-Organization"] = settings.openai_organization
            if settings.openai_project:
                headers["OpenAI-Project"] = settings.openai_project
            providers.append(
                OpenAIProvider(
                    ProviderConfig(name="openai", base_url=settings.openai_base_url),
                    client(settings.openai_base_url, headers),
                )
            )
        if settings.anthropic_api_key is not None:
            providers.append(
                AnthropicProvider(
                    ProviderConfig(
                        name="anthropic",
                        base_url=settings.anthropic_base_url,
                        default_max_tokens=settings.anthropic_default_max_tokens,
                    ),
                    client(
                        settings.anthropic_base_url,
                        {
                            "x-api-key": settings.anthropic_api_key.get_secret_value(),
                            "anthropic-version": settings.anthropic_version,
                        },
                    ),
                )
            )
        if settings.gemini_api_key is not None:
            providers.append(
                GeminiProvider(
                    ProviderConfig(name="gemini", base_url=settings.gemini_base_url),
                    client(
                        settings.gemini_base_url,
                        {"x-goog-api-key": settings.gemini_api_key.get_secret_value()},
                    ),
                )
            )
        if settings.mock_provider_active:
            providers.append(MockProvider())
        registry = cls(providers)
        log.info("providers_configured", providers=registry.names())
        return registry

    def names(self) -> list[str]:
        return sorted(self._providers)

    def has(self, name: str) -> bool:
        return name in self._providers

    def get(self, name: str) -> BaseLLMProvider:
        try:
            return self._providers[name]
        except KeyError:
            raise ProviderNotConfiguredError(f"Provider '{name}' is not configured.") from None

    async def aclose(self) -> None:
        for provider in self._providers.values():
            await provider.aclose()
