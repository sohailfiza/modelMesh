"""Pure-ASGI middleware: request context, access logging, metrics, body size limit.

Pure ASGI (instead of ``BaseHTTPMiddleware``) keeps streaming responses unbuffered.
"""

from __future__ import annotations

import json
import time
from typing import Any

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.ids import sanitize_client_request_id, uuid7
from app.observability.logging import get_logger
from app.observability.metrics import HTTP_LATENCY, HTTP_REQUESTS

log = get_logger("modelmesh.http")

REQUEST_ID_HEADER = b"x-modelmesh-request-id"
CLIENT_REQUEST_ID_HEADER = b"x-request-id"


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key == name:
            return str(value.decode("latin-1"))
    return None


def route_template(scope: Scope) -> str:
    """Low-cardinality route label, e.g. ``/admin/v1/orgs/{org_id}``.

    Rebuilt from the concrete path and matched path params, because nested FastAPI routers
    expose only the innermost route's local path in ``scope["route"]``.
    """
    if "route" not in scope:
        return "unmatched"
    path: str = scope.get("path", "")
    params = {str(v): k for k, v in scope.get("path_params", {}).items()}
    if not params:
        return path
    return "/".join(f"{{{params[seg]}}}" if seg in params else seg for seg in path.split("/"))


class RequestContextMiddleware:
    """Assigns request ids, binds log context, records metrics and an access log line."""

    def __init__(
        self, app: ASGIApp, *, trust_proxy_headers: bool = False, trusted_proxy_hops: int = 1
    ) -> None:
        self.app = app
        self.trust_proxy_headers = trust_proxy_headers
        self.trusted_proxy_hops = trusted_proxy_hops

    def _client_ip(self, scope: Scope) -> str | None:
        """The peer address, or with ``trust_proxy_headers`` the X-Forwarded-For entry appended
        by the outermost trusted proxy. Each proxy appends the address it received the request
        from, so entries to the left of that one were supplied by the client and can be forged
        (using them would let a client pick its own IP for login throttling and audit logs)."""
        if self.trust_proxy_headers:
            forwarded = _header(scope, b"x-forwarded-for")
            hops = [h.strip() for h in forwarded.split(",") if h.strip()] if forwarded else []
            if len(hops) >= self.trusted_proxy_hops:
                return hops[-self.trusted_proxy_hops][:64]
        client = scope.get("client")
        return client[0] if client else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = str(uuid7())
        client_request_id = sanitize_client_request_id(_header(scope, CLIENT_REQUEST_ID_HEADER))
        client_ip = self._client_ip(scope)
        state: dict[str, Any] = scope.setdefault("state", {})
        state["request_id"] = request_id
        state["client_request_id"] = client_request_id
        state["client_ip"] = client_ip
        state["user_agent"] = (_header(scope, b"user-agent") or "")[:512]

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)
        if client_request_id:
            structlog.contextvars.bind_contextvars(client_request_id=client_request_id)

        start = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = list(message.get("headers", []))
                headers.append((REQUEST_ID_HEADER, request_id.encode()))
                if client_request_id:
                    headers.append((CLIENT_REQUEST_ID_HEADER, client_request_id.encode()))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed = time.perf_counter() - start
            route_path = route_template(scope)
            method = scope.get("method", "")
            HTTP_REQUESTS.labels(method, route_path, str(status_code)).inc()
            HTTP_LATENCY.labels(method, route_path).observe(elapsed)
            if route_path not in ("/health", "/metrics"):
                log.info(
                    "http_request",
                    method=method,
                    route=route_path,
                    status=status_code,
                    duration_ms=round(elapsed * 1000, 2),
                    client_ip=client_ip,
                )
            structlog.contextvars.clear_contextvars()


class BodySizeLimitMiddleware:
    """Rejects bodies over ``max_bytes`` using Content-Length and by counting streamed chunks."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def _reject(self, scope: Scope, send: Send) -> None:
        state = scope.get("state", {})
        body = json.dumps(
            {
                "error": {
                    "message": f"Request body exceeds {self.max_bytes} bytes.",
                    "type": "invalid_request_error",
                    "code": "payload_too_large",
                    "param": None,
                    "request_id": state.get("request_id"),
                }
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = _header(scope, b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.max_bytes:
            await self._reject(scope, send)
            return

        received = 0
        too_large = False

        async def limited_receive() -> Message:
            nonlocal received, too_large
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    too_large = True
                    raise _BodyTooLarge
            return message

        response_started = False

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if not response_started:
                await self._reject(scope, send)
        except Exception:
            if too_large and not response_started:
                await self._reject(scope, send)
                return
            raise


class _BodyTooLarge(Exception):
    pass
