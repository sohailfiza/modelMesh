from collections.abc import AsyncIterator
from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest

from app.core.time import utcnow
from app.providers.errors import ProviderErrorKind, kind_from_status, policy_for, safe_message
from app.providers.http import iter_sse, parse_duration, parse_retry_after, transport_error


async def _lines(*lines: str) -> AsyncIterator[str]:
    for line in lines:
        yield line


async def test_sse_parser_handles_events_comments_and_multiline() -> None:
    events = [
        e
        async for e in iter_sse(
            _lines(
                ": keep-alive",
                "event: message_start",
                'data: {"a":1}',
                "",
                "data: line1",
                "data: line2",
                "",
                "data:no-space",
                "",
                "data: trailing-without-blank",
            )
        )
    ]
    assert [(e.event, e.data) for e in events] == [
        ("message_start", '{"a":1}'),
        ("message", "line1\nline2"),
        ("message", "no-space"),
        ("message", "trailing-without-blank"),
    ]


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"retry-after": "7"}, 7.0),
        ({"retry-after-ms": "1500"}, 1.5),
        ({"retry-after-ms": "250", "retry-after": "9"}, 0.25),
        ({"retry-after": "-3"}, 0.0),
        ({"retry-after": "999999"}, 3600.0),
        ({"retry-after": "garbage"}, None),
        ({}, None),
    ],
)
def test_parse_retry_after(headers: dict[str, str], expected: float | None) -> None:
    assert parse_retry_after(httpx.Headers(headers)) == expected


def test_parse_retry_after_http_date() -> None:
    when = format_datetime(utcnow() + timedelta(seconds=30), usegmt=True)
    value = parse_retry_after(httpx.Headers({"retry-after": when}))
    assert value is not None
    assert 25 <= value <= 31


@pytest.mark.parametrize(
    ("raw", "expected"), [("30s", 30.0), ("1.5s", 1.5), ("5m", None), (None, None)]
)
def test_parse_duration(raw: str | None, expected: float | None) -> None:
    assert parse_duration(raw) == expected


@pytest.mark.parametrize(
    ("exc", "kind", "billed"),
    [
        (httpx.ConnectTimeout("x"), ProviderErrorKind.TIMEOUT, False),
        (httpx.ReadTimeout("x"), ProviderErrorKind.TIMEOUT, True),
        (httpx.WriteTimeout("x"), ProviderErrorKind.TIMEOUT, True),
        (httpx.PoolTimeout("x"), ProviderErrorKind.CONNECTION, False),
        (httpx.ConnectError("x"), ProviderErrorKind.CONNECTION, False),
        (httpx.RemoteProtocolError("x"), ProviderErrorKind.CONNECTION, True),
        (httpx.ReadError("x"), ProviderErrorKind.CONNECTION, True),
    ],
)
def test_transport_error_mapping(
    exc: httpx.HTTPError, kind: ProviderErrorKind, billed: bool
) -> None:
    err = transport_error(exc, "p")
    assert err.kind is kind
    assert err.possibly_billed is billed
    assert err.retryable


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, ProviderErrorKind.INVALID_REQUEST),
        (401, ProviderErrorKind.AUTHENTICATION),
        (403, ProviderErrorKind.AUTHENTICATION),
        (404, ProviderErrorKind.NOT_FOUND),
        (408, ProviderErrorKind.TIMEOUT),
        (429, ProviderErrorKind.RATE_LIMITED),
        (500, ProviderErrorKind.SERVER_ERROR),
        (502, ProviderErrorKind.SERVER_ERROR),
        (503, ProviderErrorKind.OVERLOADED),
        (504, ProviderErrorKind.TIMEOUT),
        (529, ProviderErrorKind.OVERLOADED),
        (302, ProviderErrorKind.INVALID_RESPONSE),
    ],
)
def test_kind_from_status(status: int, kind: ProviderErrorKind) -> None:
    assert kind_from_status(status) is kind


def test_error_policies_cover_every_kind() -> None:
    for kind in ProviderErrorKind:
        policy_for(kind)
    assert not policy_for(ProviderErrorKind.INVALID_REQUEST).fallback_eligible
    assert not policy_for(ProviderErrorKind.AUTHENTICATION).retryable
    assert policy_for(ProviderErrorKind.AUTHENTICATION).fallback_eligible
    assert not policy_for(ProviderErrorKind.CONTENT_FILTER).trips_breaker


def test_safe_message_redacts_and_truncates() -> None:
    msg = safe_message("Incorrect API key provided: sk-proj-" + "a" * 40 + " " + "x" * 500)
    assert "sk-proj" not in msg
    assert len(msg) <= 300
