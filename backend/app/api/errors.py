"""Maps exceptions to the error envelope defined in API_DESIGN §2."""

from __future__ import annotations

import math
import socket
from typing import Any

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import exc as sa_exc
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.errors import AppError
from app.observability.logging import get_logger
from app.observability.metrics import DEPENDENCY_ERRORS

log = get_logger("modelmesh.errors")

_STATUS_TYPES = {
    400: ("invalid_request_error", "invalid_payload"),
    401: ("authentication_error", "invalid_credentials"),
    403: ("permission_error", "forbidden"),
    404: ("not_found_error", "resource_not_found"),
    405: ("invalid_request_error", "method_not_allowed"),
    409: ("conflict_error", "conflict"),
    413: ("invalid_request_error", "payload_too_large"),
    429: ("rate_limit_error", "rate_limited"),
}


def _request_id(request: Request) -> str | None:
    value = request.scope.get("state", {}).get("request_id")
    return str(value) if value is not None else None


def error_body(
    *, message: str, type_: str, code: str | None, param: str | None, request_id: str | None
) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": type_,
            "code": code,
            "param": param,
            "request_id": request_id,
        }
    }


async def _app_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)
    headers = {}
    if exc.retry_after_s is not None:
        headers["Retry-After"] = str(max(1, math.ceil(exc.retry_after_s)))
    if exc.status_code >= 500:
        log.error("app_error", error_type=exc.error_type, code=exc.code)
    return JSONResponse(
        error_body(
            message=exc.message,
            type_=exc.error_type,
            code=exc.code,
            param=exc.param,
            request_id=_request_id(request),
        ),
        status_code=exc.status_code,
        headers=headers,
    )


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = exc.errors()
    first = errors[0] if errors else {}
    loc = [str(p) for p in first.get("loc", ()) if p not in ("body", "query", "path")]
    message = first.get("msg", "Invalid request.")
    return JSONResponse(
        error_body(
            message=f"{'.'.join(loc)}: {message}" if loc else str(message),
            type_="invalid_request_error",
            code="validation_error",
            param=".".join(loc) or None,
            request_id=_request_id(request),
        ),
        status_code=422,
    )


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    type_, code = _STATUS_TYPES.get(exc.status_code, ("internal_error", None))
    return JSONResponse(
        error_body(
            message=str(exc.detail),
            type_=type_,
            code=code,
            param=None,
            request_id=_request_id(request),
        ),
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


# Connection-level failures reaching Postgres. Query errors (constraint violations, bad SQL) are
# not in this list: they stay 500s, because retrying will not fix them.
DATABASE_UNAVAILABLE: tuple[type[Exception], ...] = (
    ConnectionError,  # includes ConnectionRefusedError / ConnectionResetError from asyncpg
    socket.gaierror,
    sa_exc.OperationalError,
    sa_exc.InterfaceError,
    sa_exc.TimeoutError,  # connection pool exhausted
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
)


async def _database_unavailable(request: Request, exc: Exception) -> JSONResponse:
    DEPENDENCY_ERRORS.labels("postgres", "request").inc()
    log.error("database_unavailable", exc_type=type(exc).__name__)
    return JSONResponse(
        error_body(
            message="The service is temporarily unavailable. Retry shortly.",
            type_="service_unavailable",
            code="database_unavailable",
            param=None,
            request_id=_request_id(request),
        ),
        status_code=503,
        headers={"Retry-After": "5"},
    )


async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled_exception", exc_type=type(exc).__name__)
    return JSONResponse(
        error_body(
            message="An internal error occurred.",
            type_="internal_error",
            code=None,
            param=None,
            request_id=_request_id(request),
        ),
        status_code=500,
    )


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    for exc_type in DATABASE_UNAVAILABLE:
        app.add_exception_handler(exc_type, _database_unavailable)
    app.add_exception_handler(Exception, _unhandled)
