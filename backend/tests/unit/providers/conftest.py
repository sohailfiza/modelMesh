from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import respx

from app.providers.anthropic import AnthropicProvider
from app.providers.base import ProviderConfig
from app.providers.gemini import GeminiProvider
from app.providers.http import ProviderTimeout, build_client
from app.providers.openai import OpenAIProvider

OPENAI_URL = "https://openai.test/v1"
ANTHROPIC_URL = "https://anthropic.test"
GEMINI_URL = "https://gemini.test/v1beta"


def _client(base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    return build_client(
        base_url=base_url,
        headers=headers,
        timeout=ProviderTimeout(connect=1, read=2, write=1, pool=1),
        max_connections=10,
        max_keepalive=2,
    )


@pytest.fixture
def mock_http() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
async def openai(mock_http: respx.MockRouter) -> AsyncIterator[OpenAIProvider]:
    p = OpenAIProvider(
        ProviderConfig(name="openai", base_url=OPENAI_URL),
        _client(OPENAI_URL, {"Authorization": "Bearer sk-test-openai-key-0000000000"}),
    )
    yield p
    await p.aclose()


@pytest.fixture
async def anthropic(mock_http: respx.MockRouter) -> AsyncIterator[AnthropicProvider]:
    p = AnthropicProvider(
        ProviderConfig(name="anthropic", base_url=ANTHROPIC_URL, default_max_tokens=1024),
        _client(ANTHROPIC_URL, {"x-api-key": "sk-ant-test", "anthropic-version": "2023-06-01"}),
    )
    yield p
    await p.aclose()


@pytest.fixture
async def gemini(mock_http: respx.MockRouter) -> AsyncIterator[GeminiProvider]:
    p = GeminiProvider(
        ProviderConfig(name="gemini", base_url=GEMINI_URL),
        _client(GEMINI_URL, {"x-goog-api-key": "AIza-test"}),
    )
    yield p
    await p.aclose()
