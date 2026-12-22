"""Streams a real HTTP/1.1 SSE response over a TCP socket through the OpenAI adapter and the
gateway's heartbeat wrapper. respx mocks bypass the network stack; this test exercises httpx /
httpcore reading the stream from more than one asyncio task, which the heartbeat requires."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator

import pytest

from app.gateway.service import _with_heartbeat
from app.providers.base import ProviderConfig
from app.providers.http import ProviderTimeout, build_client
from app.providers.openai import OpenAIProvider
from app.providers.schemas import ChatRequest, StreamAccumulator


def _chunk(text: str | None, finish: str | None = None) -> bytes:
    delta = {"content": text} if text is not None else {}
    body = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    data = f"data: {json.dumps(body)}\n\n".encode()
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


async def _serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.readuntil(b"\r\n\r\n")  # request headers; the body is not needed
    writer.write(
        b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"
    )
    await writer.drain()
    for word in ["alpha ", "beta ", "gamma"]:
        await asyncio.sleep(0.12)
        writer.write(_chunk(word))
        await writer.drain()
    writer.write(_chunk(None, "stop"))
    done = b"data: [DONE]\n\n"
    writer.write(f"{len(done):x}\r\n".encode() + done + b"\r\n0\r\n\r\n")
    await writer.drain()
    writer.close()


@pytest.fixture
async def server() -> AsyncIterator[str]:
    srv = await asyncio.start_server(_serve, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    async with srv:
        yield f"http://127.0.0.1:{port}/v1"


async def test_heartbeat_over_real_socket(server: str) -> None:
    client = build_client(
        base_url=server,
        headers={"authorization": "Bearer test"},
        timeout=ProviderTimeout(connect=2, read=5, write=2, pool=2),
        max_connections=2,
        max_keepalive=0,
    )
    provider = OpenAIProvider(ProviderConfig(name="openai", base_url=server), client)
    req = ChatRequest.model_validate({"model": "m", "messages": [{"role": "user", "content": "x"}]})
    events = provider.stream(req)
    first = await anext(events)  # read in this task...
    acc = StreamAccumulator()
    pings = 0
    async for ev in _with_heartbeat(first, events, 0.05, time.monotonic() + 10):
        if ev is None:
            pings += 1  # ...the rest from heartbeat helper tasks
        else:
            acc.add(ev)
    await client.aclose()
    assert acc.text == "alpha beta gamma"
    assert pings >= 2
