"""``POST /v1/chat/completions``: thin HTTP adapter over ``ChatCompletionService``."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.api.deps import require_scope
from app.api.gateway.deps import GatewayDep
from app.core.errors import InvalidRequestError
from app.gateway.idempotency import MAX_KEY_LENGTH
from app.gateway.schemas import GatewayChatRequest
from app.gateway.service import GatewayContext
from app.tenants.principals import ApiKeyPrincipal
from app.tenants.rbac import ApiKeyScope

router = APIRouter()


@router.post("/chat/completions", response_model=None)
async def chat_completions(
    body: GatewayChatRequest,
    request: Request,
    gateway: GatewayDep,
    principal: Annotated[ApiKeyPrincipal, require_scope(ApiKeyScope.CHAT)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> Response:
    if idempotency_key is not None and (
        not idempotency_key.isprintable() or not 1 <= len(idempotency_key) <= MAX_KEY_LENGTH
    ):
        raise InvalidRequestError(
            f"Idempotency-Key must be 1-{MAX_KEY_LENGTH} printable characters.",
            param="Idempotency-Key",
        )
    state = request.scope.get("state", {})
    ctx = GatewayContext(
        principal=principal,
        request_id=uuid.UUID(state["request_id"]),
        client_request_id=state.get("client_request_id"),
        idempotency_key=idempotency_key,
    )
    if body.stream:
        stream = await gateway.chat.stream(body, ctx)
        return StreamingResponse(
            stream.events, media_type="text/event-stream", headers=stream.headers
        )
    result = await gateway.chat.complete(body, ctx)
    return JSONResponse(result.body, status_code=result.status_code, headers=result.headers)
