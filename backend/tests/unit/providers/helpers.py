"""Shared helpers for provider adapter tests.

Vendor payloads in these tests are hand-written from each provider's public API documentation;
they are not recordings of live traffic. Live behaviour is covered by the opt-in ``live`` tests.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from app.providers.base import BaseLLMProvider
from app.providers.schemas import ChatRequest, StreamAccumulator


def sse(*events: Any, event_names: list[str] | None = None) -> bytes:
    out = []
    for i, ev in enumerate(events):
        data = ev if isinstance(ev, str) else json.dumps(ev)
        name = event_names[i] if event_names else None
        out.append((f"event: {name}\n" if name else "") + f"data: {data}\n\n")
    return "".join(out).encode()


def sse_response(body: bytes, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body, headers={"content-type": "text/event-stream"})


async def collect(provider: BaseLLMProvider, req: ChatRequest) -> StreamAccumulator:
    acc = StreamAccumulator()
    async for event in provider.stream(req):
        acc.add(event)
    return acc


def request(**kw: Any) -> ChatRequest:
    base: dict[str, Any] = {
        "model": kw.pop("model", "test-model"),
        "messages": kw.pop(
            "messages",
            [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi"}],
        ),
    }
    base.update(kw)
    return ChatRequest.model_validate(base)
