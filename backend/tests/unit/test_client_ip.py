"""Client address used for login throttling and audit logs must not be client-forgeable."""

from __future__ import annotations

from typing import Any

import pytest

from app.observability.middleware import RequestContextMiddleware


async def _noop(scope: Any, receive: Any, send: Any) -> None:  # pragma: no cover
    return None


def _scope(xff: str | None, peer: str = "10.0.0.5") -> dict[str, Any]:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    return {"type": "http", "headers": headers, "client": (peer, 5000)}


def test_proxy_headers_ignored_unless_trusted() -> None:
    mw = RequestContextMiddleware(_noop)
    assert mw._client_ip(_scope("1.2.3.4")) == "10.0.0.5"


@pytest.mark.parametrize(
    ("xff", "hops", "expected"),
    [
        # nginx appends the real peer; a forged left-most entry is ignored.
        ("6.6.6.6, 203.0.113.9", 1, "203.0.113.9"),
        ("203.0.113.9", 1, "203.0.113.9"),
        # load balancer + nginx: the client is two places from the right.
        ("6.6.6.6, 203.0.113.9, 10.1.0.2", 2, "203.0.113.9"),
        # fewer entries than proxies: fall back to the TCP peer.
        ("203.0.113.9", 2, "10.0.0.5"),
        ("", 1, "10.0.0.5"),
    ],
)
def test_trusted_proxy_uses_entry_appended_by_proxy(xff: str, hops: int, expected: str) -> None:
    mw = RequestContextMiddleware(_noop, trust_proxy_headers=True, trusted_proxy_hops=hops)
    assert mw._client_ip(_scope(xff)) == expected


def test_forged_entries_cannot_vary_the_address() -> None:
    mw = RequestContextMiddleware(_noop, trust_proxy_headers=True)
    seen = {mw._client_ip(_scope(f"198.51.100.{i}, 203.0.113.9")) for i in range(20)}
    assert seen == {"203.0.113.9"}
