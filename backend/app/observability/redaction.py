"""Redaction of secrets from log events.

Applied as a structlog processor, so it covers every log line, including stdlib loggers routed
through structlog. Prompt and response text must never be passed to loggers in the first place;
this is a second line of defense for credentials.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(
    # "token" must not match token *counts* (input_tokens, max_tokens, token_count, ...).
    r"(authorization|api[-_]?key|password|passwd|secret|cookie|pepper|credential"
    r"|token(?!s|_count|_type|_usage))",
    re.IGNORECASE,
)
_SENSITIVE_VALUE_PATTERNS = [
    re.compile(r"mm_(?:live|test)_[A-Za-z0-9]{8}_[A-Za-z0-9]{40,50}"),  # ModelMesh keys
    re.compile(r"sk-(?:ant-)?[A-Za-z0-9_\-]{16,}"),  # OpenAI / Anthropic style
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),  # Google API keys
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-~+/]+=*"),
]
_MAX_DEPTH = 6


def redact_value(value: str) -> str:
    for pattern in _SENSITIVE_VALUE_PATTERNS:
        value = pattern.sub(REDACTED, value)
    return value


def redact_obj(obj: Any, depth: int, *, max_depth: int = _MAX_DEPTH) -> Any:
    if depth > max_depth:
        return obj
    if isinstance(obj, Mapping):
        return {
            k: (
                REDACTED
                if isinstance(k, str) and _SENSITIVE_KEY.search(k)
                else redact_obj(v, depth + 1, max_depth=max_depth)
            )
            for k, v in obj.items()
        }
    if isinstance(obj, list | tuple):
        return [redact_obj(v, depth + 1, max_depth=max_depth) for v in obj]
    if isinstance(obj, str):
        return redact_value(obj)
    return obj


def redact_event(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    for key in list(event_dict.keys()):
        if key == "event":
            if isinstance(event_dict[key], str):
                event_dict[key] = redact_value(event_dict[key])
            continue
        if _SENSITIVE_KEY.search(key):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = redact_obj(event_dict[key], 0)
    return event_dict
