"""Live provider smoke tests. **These call paid APIs.**

Excluded by default (``addopts = -m 'not live'``). Run explicitly with keys in the environment:

    OPENAI_API_KEY=... LIVE_OPENAI_MODEL=gpt-4o-mini uv run pytest -m live tests/live

Each test sends one tiny request (max 16 output tokens). A provider is skipped when its key or
model variable is missing.
"""

import os

import pytest
from pydantic import SecretStr

from app.core.settings import Settings
from app.providers.registry import ProviderRegistry
from app.providers.schemas import ChatRequest, StreamAccumulator

pytestmark = pytest.mark.live

PROVIDERS = [
    ("openai", "OPENAI_API_KEY", "LIVE_OPENAI_MODEL"),
    ("anthropic", "ANTHROPIC_API_KEY", "LIVE_ANTHROPIC_MODEL"),
    ("gemini", "GEMINI_API_KEY", "LIVE_GEMINI_MODEL"),
]


@pytest.mark.parametrize(("provider", "key_var", "model_var"), PROVIDERS)
async def test_live_complete_and_stream(provider: str, key_var: str, model_var: str) -> None:
    key, model = os.environ.get(key_var), os.environ.get(model_var)
    if not key or not model:
        pytest.skip(f"{key_var} / {model_var} not set")
    settings = Settings.model_validate(
        {"env": "test", "mock_provider_enabled": False, f"{provider}_api_key": SecretStr(key)}
    )
    registry = ProviderRegistry.from_settings(settings)
    adapter = registry.get(provider)
    req = ChatRequest.model_validate(
        {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with the single word: pong"}],
            "max_tokens": 16,
            "temperature": 0,
        }
    )
    try:
        resp = await adapter.complete(req)
        assert resp.content.strip()
        assert resp.usage is not None
        assert resp.usage.input_tokens > 0

        acc = StreamAccumulator()
        async for event in adapter.stream(req):
            acc.add(event)
        assert acc.text.strip()
        assert acc.finish_reason is not None
    finally:
        await registry.aclose()
