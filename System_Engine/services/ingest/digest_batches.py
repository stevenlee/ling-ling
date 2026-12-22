"""Condense the Part digests of a very long document in batches.

Synthesis and its critique read every Part digest in one prompt. For documents
of roughly 120+ Parts that prompt outgrows the model's context, and Ollama
silently keeps only the last Parts (2026-12-21: a 244-Part book summarized from
its final quarter). Condensing consecutive batches first lets both steps see
the whole document. Documents that fit are passed through untouched.
"""

from __future__ import annotations

import logging
import re

from core.retrying import reroll
from core.utils import digest_value_to_text
from services.llm.context_budget import context_limit, estimate_tokens

_BATCH_SHARE = 3 / 8  # of the context, per batch input
_RESULT_SHARE = 3 / 8  # of the context, for all condensed batches together
_MAX_BATCH_RESULT_TOKENS = 2_000
_PART_REF_RE = re.compile(
    r"Parts?\s*(\d+)(?:\s*(?:[-–—~～至到、,]|and)\s*(?:Part\s*)?(\d+))?", re.I
)


def fit_digests(llm, title: str, digests: list) -> tuple[list, int]:
    """Return ``(digests_to_use, batch_count)``; 0 batches means unchanged."""
    limit = context_limit(getattr(llm, "provider", None))
    if limit is None or not digests:
        return digests, 0
    rendered = [llm.format_digest_for_prompt(d) for d in digests]
    sizes = [estimate_tokens(text) for text in rendered]
    # The last third is for instructions, critique findings, the candidate
    # text and the answer itself.
    if sum(sizes) <= limit * 2 // 3:
        return digests, 0

    batches = _split(sizes, int(limit * _BATCH_SHARE))
    share = min(_MAX_BATCH_RESULT_TOKENS, int(limit * _RESULT_SHARE) // len(batches))
    logging.info(
        f"{title}: {len(digests)} Part digests exceed the model context; "
        f"condensing them in {len(batches)} batches."
    )
    condensed = []
    for start, end in batches:
        numbers = [_part_number(d, i + 1) for i, d in enumerate(digests)][start:end]
        body = _condense(llm, title, "\n\n".join(rendered[start:end]), numbers, share)
        if body is None:
            logging.warning(
                f"{title}: could not condense Parts {numbers[0]}-{numbers[-1]}; listing theses."
            )
            body = _theses(digests[start:end], numbers, share)
        condensed.append(f"### Parts {numbers[0]}–{numbers[-1]}\n{body}")
    return condensed, len(batches)


def _split(sizes: list[int], budget: int) -> list[tuple[int, int]]:
    batches, start, used = [], 0, 0
    for i, size in enumerate(sizes):
        if i > start and used + size > budget:
            batches.append((start, i))
            start, used = i, 0
        used += size
    batches.append((start, len(sizes)))
    return batches


def _part_number(digest, fallback: int) -> int:
    value = digest.get("part") if isinstance(digest, dict) else None
    return value if isinstance(value, int) else fallback


def _condense(llm, title: str, text: str, numbers: list[int], share: int) -> str | None:
    def attempt(n: int) -> str:
        return llm.condense_digests(
            title,
            text,
            first_part=numbers[0],
            last_part=numbers[-1],
            target_tokens=share,
            attempt=n,
        )

    def usable(result) -> bool:
        return (
            isinstance(result, str)
            and covers_parts(result, numbers)
            and estimate_tokens(result) <= share * 1.5
        )

    return reroll(
        attempt,
        usable,
        attempts=2,
        fallback=None,
        swallow_errors=True,
        on_error=lambda n, e: logging.warning(
            f"Condensing digests failed for {title} (attempt {n}): {e}"
        ),
    )


def covers_parts(text: str, numbers: list[int]) -> bool:
    """Whether the cited Parts reach into the first and last third of a batch.

    A reply cut off or stopped early would otherwise lose Parts unnoticed.
    """
    cited: set[int] = set()
    for match in _PART_REF_RE.finditer(text):
        cited.update(int(g) for g in match.groups() if g)
    third = max(1, len(numbers) // 3)
    return bool(cited & set(numbers[:third])) and bool(cited & set(numbers[-third:]))


def _theses(digests: list, numbers: list[int], share: int) -> str:
    """Model-free fallback: every Part keeps one line, cut to an equal length."""
    # At least as many characters as tokens, so this stays within the share.
    room = max(20, share // len(digests) - 8)
    lines = []
    for number, digest in zip(numbers, digests):
        if isinstance(digest, dict):
            thesis = digest_value_to_text(digest.get("thesis", "")) or str(digest.get("title", ""))
        else:
            thesis = str(digest or "")
        thesis = " ".join(thesis.split())
        lines.append(f"- Part {number}: {thesis[:room]}{'…' if len(thesis) > room else ''}")
    return "\n".join(lines)
