"""HTTP plumbing shared by adapters: client factory, timeouts, Retry-After, SSE parsing."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import httpx

from app.core.time import utcnow
from app.providers.errors import ProviderError, ProviderErrorKind

_MAX_RETRY_AFTER_S = 3600.0


@dataclass(frozen=True, slots=True)
class ProviderTimeout:
    """Per-attempt timeouts. For streams, ``read`` bounds the gap between chunks."""

    connect: float = 5.0
    read: float = 120.0
    write: float = 30.0
    pool: float = 5.0

    def to_httpx(self) -> httpx.Timeout:
        return httpx.Timeout(connect=self.connect, read=self.read, write=self.write, pool=self.pool)


def build_client(
    *,
    base_url: str,
    headers: dict[str, str],
    timeout: ProviderTimeout,
    max_connections: int,
    max_keepalive: int,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        headers=headers,
        timeout=timeout.to_httpx(),
        limits=httpx.Limits(
            max_connections=max_connections, max_keepalive_connections=max_keepalive
        ),
        follow_redirects=False,  # never follow redirects to unexpected hosts
    )


def parse_retry_after(headers: httpx.Headers) -> float | None:
    """Seconds to wait from ``retry-after-ms`` or ``retry-after`` (seconds or HTTP date)."""
    raw_ms = headers.get("retry-after-ms")
    if raw_ms:
        try:
            return min(max(float(raw_ms) / 1000.0, 0.0), _MAX_RETRY_AFTER_S)
        except ValueError:
            pass
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        return min(max(float(raw), 0.0), _MAX_RETRY_AFTER_S)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    return min(max((when - utcnow()).total_seconds(), 0.0), _MAX_RETRY_AFTER_S)


def parse_duration(value: str | None) -> float | None:
    """Parse protobuf JSON durations such as ``"30s"`` or ``"1.5s"``."""
    if not value or not value.endswith("s"):
        return None
    try:
        return min(max(float(value[:-1]), 0.0), _MAX_RETRY_AFTER_S)
    except ValueError:
        return None


def transport_error(exc: httpx.HTTPError, provider: str) -> ProviderError:
    """Map httpx transport failures. Status-code errors are handled by the adapter."""
    if isinstance(exc, httpx.ConnectTimeout):
        return ProviderError(
            ProviderErrorKind.TIMEOUT, provider=provider, message="connect timeout"
        )
    if isinstance(exc, httpx.PoolTimeout):
        # Local connection-pool exhaustion: the request never left this process.
        return ProviderError(
            ProviderErrorKind.CONNECTION, provider=provider, message="connection pool exhausted"
        )
    if isinstance(exc, httpx.WriteTimeout):
        return ProviderError(
            ProviderErrorKind.TIMEOUT,
            provider=provider,
            message="write timeout",
            possibly_billed=True,
        )
    if isinstance(exc, httpx.ReadTimeout):
        return ProviderError(
            ProviderErrorKind.TIMEOUT,
            provider=provider,
            message="read timeout",
            possibly_billed=True,
        )
    if isinstance(exc, httpx.ConnectError):
        return ProviderError(
            ProviderErrorKind.CONNECTION, provider=provider, message="connect error"
        )
    if isinstance(exc, httpx.RemoteProtocolError | httpx.ReadError | httpx.WriteError):
        return ProviderError(
            ProviderErrorKind.CONNECTION,
            provider=provider,
            message=f"connection dropped ({type(exc).__name__})",
            possibly_billed=True,
        )
    return ProviderError(
        ProviderErrorKind.CONNECTION, provider=provider, message=type(exc).__name__
    )


@dataclass(frozen=True, slots=True)
class SSEEvent:
    event: str
    data: str


async def iter_sse(lines: AsyncIterator[str]) -> AsyncIterator[SSEEvent]:
    """Minimal WHATWG server-sent-events parser over decoded lines."""
    event = ""
    data: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r")
        if not line:
            if data:
                yield SSEEvent(event=event or "message", data="\n".join(data))
            event, data = "", []
            continue
        if line.startswith(":"):
            continue  # comment / keep-alive
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            event = value
        elif name == "data":
            data.append(value)
        # "id" and "retry" are irrelevant for single-shot provider streams.
    if data:
        yield SSEEvent(event=event or "message", data="\n".join(data))
