"""Normalized provider errors (LLD §3.3).

Adapters translate every vendor failure into a ``ProviderError`` with a ``kind``. The reliability
engine decides on retries, fallbacks and circuit breaking from ``kind`` alone, never from vendor
strings.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.observability.redaction import redact_value

_MAX_MESSAGE = 300


class ProviderErrorKind(StrEnum):
    RATE_LIMITED = "rate_limited"
    QUOTA_EXCEEDED = "quota_exceeded"
    OVERLOADED = "overloaded"
    SERVER_ERROR = "server_error"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    AUTHENTICATION = "authentication"
    CONTEXT_LENGTH = "context_length"
    CONTENT_FILTER = "content_filter"
    INVALID_REQUEST = "invalid_request"
    INVALID_RESPONSE = "invalid_response"
    NOT_FOUND = "not_found"


@dataclass(frozen=True, slots=True)
class ErrorPolicy:
    retryable: bool  # retry the same candidate
    fallback_eligible: bool  # try another candidate
    trips_breaker: bool  # counts as a failure for the circuit breaker


_POLICIES: dict[ProviderErrorKind, ErrorPolicy] = {
    ProviderErrorKind.RATE_LIMITED: ErrorPolicy(True, True, True),
    ProviderErrorKind.QUOTA_EXCEEDED: ErrorPolicy(False, True, True),
    ProviderErrorKind.OVERLOADED: ErrorPolicy(True, True, True),
    ProviderErrorKind.SERVER_ERROR: ErrorPolicy(True, True, True),
    ProviderErrorKind.TIMEOUT: ErrorPolicy(True, True, True),
    ProviderErrorKind.CONNECTION: ErrorPolicy(True, True, True),
    ProviderErrorKind.AUTHENTICATION: ErrorPolicy(False, True, False),
    # Fallback only to a model with a larger context window (enforced by the router).
    ProviderErrorKind.CONTEXT_LENGTH: ErrorPolicy(False, True, False),
    # Whether to fall back on a safety refusal is a policy decision (default: no).
    ProviderErrorKind.CONTENT_FILTER: ErrorPolicy(False, False, False),
    ProviderErrorKind.INVALID_REQUEST: ErrorPolicy(False, False, False),
    ProviderErrorKind.INVALID_RESPONSE: ErrorPolicy(True, True, True),
    ProviderErrorKind.NOT_FOUND: ErrorPolicy(False, True, False),
}


def policy_for(kind: ProviderErrorKind) -> ErrorPolicy:
    return _POLICIES[kind]


def safe_message(text: str | None) -> str:
    """Provider messages can echo request content or credentials: redact and truncate."""
    if not text:
        return ""
    cleaned = redact_value(" ".join(text.split()))
    return cleaned if len(cleaned) <= _MAX_MESSAGE else cleaned[: _MAX_MESSAGE - 1] + "…"


class ProviderError(Exception):
    def __init__(
        self,
        kind: ProviderErrorKind,
        *,
        provider: str,
        message: str = "",
        status_code: int | None = None,
        retry_after_s: float | None = None,
        provider_code: str | None = None,
        possibly_billed: bool = False,
    ) -> None:
        self.kind = kind
        self.provider = provider
        self.message = safe_message(message) or kind.value
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.provider_code = provider_code
        # True when the request may have reached the model before failing (e.g. read timeout),
        # so the provider may bill for it even though we got no usage back.
        self.possibly_billed = possibly_billed
        super().__init__(f"[{provider}] {kind.value}: {self.message}")

    @property
    def policy(self) -> ErrorPolicy:
        return policy_for(self.kind)

    @property
    def retryable(self) -> bool:
        return self.policy.retryable

    @property
    def fallback_eligible(self) -> bool:
        return self.policy.fallback_eligible


def kind_from_status(status: int) -> ProviderErrorKind:
    """Default HTTP status mapping; adapters refine it from the error body."""
    if status in (401, 403):
        return ProviderErrorKind.AUTHENTICATION
    if status == 404:
        return ProviderErrorKind.NOT_FOUND
    if status in (408, 504):
        return ProviderErrorKind.TIMEOUT
    if status == 429:
        return ProviderErrorKind.RATE_LIMITED
    if status in (503, 529):
        return ProviderErrorKind.OVERLOADED
    if status >= 500:
        return ProviderErrorKind.SERVER_ERROR
    if 300 <= status < 400:
        # Redirects are never followed (SSRF hygiene); an unexpected one is a bad response.
        return ProviderErrorKind.INVALID_RESPONSE
    return ProviderErrorKind.INVALID_REQUEST
