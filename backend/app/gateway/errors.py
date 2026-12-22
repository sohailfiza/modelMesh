"""Maps reliability failures to client-facing errors (API_DESIGN §2)."""

from __future__ import annotations

from app.core.errors import (
    AppError,
    BadGatewayError,
    BudgetExceededError,
    GatewayTimeoutError,
    InvalidRequestError,
    RateLimitError,
    ServiceUnavailableError,
)
from app.providers.errors import ProviderErrorKind
from app.reliability.executor import ExecutionFailedError


def execution_error(exc: ExecutionFailedError) -> AppError:
    if exc.reason == "deadline":
        return GatewayTimeoutError(
            "The request deadline was reached before a provider answered.",
            code="deadline_exceeded",
        )
    err = exc.error
    if exc.reason == "budget_exceeded" and err is None:
        return BudgetExceededError(
            "Every eligible model would exceed a hard budget limit. Lowering max_tokens reduces "
            "the amount reserved per request."
        )
    if err is None:
        return ServiceUnavailableError(
            "All candidate models are temporarily unavailable (circuit open).",
            code="no_eligible_model",
            retry_after_s=5,
        )
    k = err.kind
    if k is ProviderErrorKind.TIMEOUT:
        return GatewayTimeoutError()
    if k is ProviderErrorKind.RATE_LIMITED:
        return RateLimitError(
            "The upstream provider is rate limiting requests.",
            code="provider_rate_limited",
            retry_after_s=err.retry_after_s or 1,
        )
    if k is ProviderErrorKind.CONTEXT_LENGTH:
        return InvalidRequestError(
            "The request exceeds the model's context window.", code="context_length_exceeded"
        )
    if k is ProviderErrorKind.CONTENT_FILTER:
        return InvalidRequestError(
            "The provider declined the request under its content policy.", code="content_filter"
        )
    if k is ProviderErrorKind.INVALID_REQUEST:
        # The adapter already redacted and truncated the provider message.
        return InvalidRequestError(
            f"The provider rejected the request: {err.message}", code="provider_rejected_request"
        )
    codes = {
        ProviderErrorKind.AUTHENTICATION: "provider_auth_failed",
        ProviderErrorKind.QUOTA_EXCEEDED: "provider_quota_exceeded",
        ProviderErrorKind.NOT_FOUND: "provider_model_not_found",
        ProviderErrorKind.INVALID_RESPONSE: "provider_invalid_response",
    }
    return BadGatewayError(code=codes.get(k, "all_candidates_failed"))
