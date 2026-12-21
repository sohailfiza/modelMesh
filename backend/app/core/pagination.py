"""Opaque cursor pagination over UUIDv7 primary keys (time-ordered, newest first)."""

from __future__ import annotations

import base64
import binascii
import uuid

from pydantic import BaseModel, Field

from app.core.errors import InvalidRequestError


class Page[T](BaseModel):
    data: list[T]
    next_cursor: str | None = None


class PageParams(BaseModel):
    limit: int = Field(default=50, ge=1, le=200)
    cursor: str | None = None


def encode_cursor(last_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(last_id.bytes).decode().rstrip("=")


def decode_cursor(cursor: str | None) -> uuid.UUID | None:
    if not cursor:
        return None
    try:
        return uuid.UUID(bytes=base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError) as exc:
        raise InvalidRequestError("Invalid cursor.", code="invalid_cursor", param="cursor") from exc
