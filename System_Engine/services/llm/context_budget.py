"""Input-size estimates for providers that truncate silently.

Ollama does not reject an input larger than ``num_ctx``: it drops the older
half and answers from the rest, and the call is recorded as a success. The
only sign is a reported prompt size near half the context.
"""

from __future__ import annotations

import re
from typing import Any

from core.config import settings

_CJK_RE = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")
# Fitted on 2,500 traced gemma4 calls (0.84 / 0.28), rounded up a little.
_TOKENS_PER_CJK_CHAR = 0.85
_TOKENS_PER_OTHER_CHAR = 0.35


class InputTooLongError(ValueError):
    """The input cannot fit the model's context, so part of it would be lost."""


def estimate_tokens(text: Any) -> int:
    if not isinstance(text, str):
        return 0
    cjk = len(_CJK_RE.findall(text))
    return int(cjk * _TOKENS_PER_CJK_CHAR + (len(text) - cjk) * _TOKENS_PER_OTHER_CHAR)


def context_limit(provider: Any) -> int | None:
    """The context size requests are sent with, or None when not controlled here."""
    return settings.MEMORY_LIMIT if provider == "ollama" else None


def exceeds_context(provider: Any, *texts: Any) -> bool:
    limit = context_limit(provider)
    return limit is not None and sum(map(estimate_tokens, texts)) > limit
