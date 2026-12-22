"""Token estimation without vendor tokenizers.

This is a deliberate approximation (about 4 characters per token, plus per-message overhead).
It is used for routing filters (context window, max cost), budget reservations, and as the
fallback when a provider reports no usage, in which case the record is marked ``estimated``.
"""

from __future__ import annotations

import math

from app.providers.schemas import ChatRequest, ImagePart

CHARS_PER_TOKEN = 4
PER_MESSAGE_OVERHEAD = 4
PER_IMAGE_TOKENS = 1000  # coarse; vendors charge by resolution


def estimate_text_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN) if text else 0


def estimate_input_tokens(req: ChatRequest) -> int:
    total = 3  # reply priming
    for msg in req.messages:
        total += PER_MESSAGE_OVERHEAD + estimate_text_tokens(msg.text())
        if isinstance(msg.content, list):
            total += PER_IMAGE_TOKENS * sum(isinstance(p, ImagePart) for p in msg.content)
    return total
