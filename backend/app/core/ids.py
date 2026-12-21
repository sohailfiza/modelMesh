"""Identifier helpers.

UUIDv7 (RFC 9562) gives time-ordered primary keys, which keeps B-tree inserts local. Ordering is
millisecond-granular; ids created within the same millisecond are ordered randomly.
"""

from __future__ import annotations

import re
import secrets
import time
import uuid

_CLIENT_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def uuid7() -> uuid.UUID:
    ts_ms = time.time_ns() // 1_000_000
    raw = bytearray(ts_ms.to_bytes(6, "big") + secrets.token_bytes(10))
    raw[6] = (raw[6] & 0x0F) | 0x70  # version 7
    raw[8] = (raw[8] & 0x3F) | 0x80  # RFC 4122 variant
    return uuid.UUID(bytes=bytes(raw))


def sanitize_client_request_id(value: str | None) -> str | None:
    """Return the client-supplied request id if it is safe to echo and store, else None."""
    if value and _CLIENT_REQUEST_ID.match(value):
        return value
    return None
