"""``POST /v1/feedback``: a score and/or label for one of the project's requests."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter

from app.api.deps import SessionDep, require_scope
from app.experiments.feedback import FeedbackIn, FeedbackOut, submit_feedback
from app.tenants.principals import ApiKeyPrincipal
from app.tenants.rbac import ApiKeyScope

router = APIRouter()


@router.post("/feedback", response_model=FeedbackOut)
async def post_feedback(
    body: FeedbackIn,
    session: SessionDep,
    principal: Annotated[ApiKeyPrincipal, require_scope(ApiKeyScope.CHAT)],
) -> FeedbackOut:
    return await submit_feedback(session, principal, body)
