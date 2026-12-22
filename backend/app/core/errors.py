"""Application error hierarchy.

Every error that reaches a client is an ``AppError``. Messages must be safe to show to clients:
no secrets, no raw provider bodies, no stack traces.
"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    status_code: int = 500
    error_type: str = "internal_error"
    default_code: str | None = None
    default_message: str = "An internal error occurred."

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        param: str | None = None,
        retry_after_s: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = message or self.default_message
        self.code = code or self.default_code
        self.param = param
        self.retry_after_s = retry_after_s
        self.details = details
        super().__init__(self.message)


class InvalidRequestError(AppError):
    status_code = 400
    error_type = "invalid_request_error"
    default_code = "invalid_payload"
    default_message = "The request is invalid."


class AuthenticationError(AppError):
    status_code = 401
    error_type = "authentication_error"
    default_code = "invalid_credentials"
    default_message = "Authentication failed."


class PermissionDeniedError(AppError):
    status_code = 403
    error_type = "permission_error"
    default_code = "insufficient_role"
    default_message = "You do not have permission to perform this action."


class BudgetExceededError(AppError):
    status_code = 402
    error_type = "budget_exceeded_error"
    default_code = "budget_exceeded"
    default_message = "A hard budget limit has been reached."


class NotFoundError(AppError):
    status_code = 404
    error_type = "not_found_error"
    default_code = "resource_not_found"
    default_message = "The requested resource was not found."


class ConflictError(AppError):
    status_code = 409
    error_type = "conflict_error"
    default_code = "conflict"
    default_message = "The request conflicts with the current state of the resource."


class PayloadTooLargeError(AppError):
    status_code = 413
    error_type = "invalid_request_error"
    default_code = "payload_too_large"
    default_message = "The request body is too large."


class RateLimitError(AppError):
    status_code = 429
    error_type = "rate_limit_error"
    default_code = "rate_limited"
    default_message = "Too many requests."


class ServiceUnavailableError(AppError):
    status_code = 503
    error_type = "service_unavailable"
    default_code = "dependency_unavailable"
    default_message = "A required dependency is unavailable."


class BadGatewayError(AppError):
    status_code = 502
    error_type = "provider_error"
    default_code = "all_candidates_failed"
    default_message = "The upstream model provider failed to produce a response."


class GatewayTimeoutError(AppError):
    status_code = 504
    error_type = "upstream_timeout"
    default_code = "provider_timeout"
    default_message = "The upstream model provider did not respond in time."
