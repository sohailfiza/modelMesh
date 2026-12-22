"""Cache keys (LLD §8.2-8.3).

- ``namespace`` scopes entries to tenant, project, requested model, routing policy version, the
  prompt version (when the request used a managed prompt) and the org/project cache
  generations (bumping a generation invalidates in O(1)).
- ``exact_key`` covers the whole request: messages and every generation parameter.
- ``context_hash`` covers everything *except* the final user message, which is the only part the
  semantic cache compares approximately.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from app.gateway.schemas import GatewayChatRequest

# Fields that do not change the model's output and so are not part of any key.
_NON_GENERATION = {"model", "stream", "stream_options", "user", "modelmesh"}


def _digest(value: Any) -> bytes:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).digest()


def generation_params(body: GatewayChatRequest) -> dict[str, Any]:
    data = body.model_dump(mode="json", exclude_none=True, exclude=_NON_GENERATION | {"messages"})
    if "max_completion_tokens" in data:  # the two spellings mean the same limit
        data["max_tokens"] = data.pop("max_completion_tokens")
    return data


def namespace(
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    requested_model: str,
    policy_id: uuid.UUID | None,
    policy_version: int,
    strategy: str,
    generations: tuple[int, int],
    prompt_version_id: uuid.UUID | None = None,
) -> bytes:
    return _digest(
        [
            str(organization_id),
            str(project_id),
            requested_model,
            str(policy_id),
            policy_version,
            strategy,
            str(prompt_version_id) if prompt_version_id is not None else None,
            list(generations),
        ]
    )


def _messages(body: GatewayChatRequest) -> list[dict[str, Any]]:
    return [m.model_dump(mode="json", exclude_none=True) for m in body.messages]


def exact_key(body: GatewayChatRequest) -> bytes:
    return _digest({"messages": _messages(body), "params": generation_params(body)})


def context_hash(body: GatewayChatRequest) -> bytes:
    return _digest({"context": _messages(body)[:-1], "params": generation_params(body)})


def final_user_text(body: GatewayChatRequest) -> str | None:
    """The last message's text if it is a plain-text user message, else None (not cacheable
    semantically: images and non-user final turns are never approximated)."""
    last = body.messages[-1]
    if last.role != "user" or last.has_images():
        return None
    return last.text() or None
