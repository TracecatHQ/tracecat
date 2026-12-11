"""Generate concise session titles from the first user prompt."""

from __future__ import annotations

import re
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.llm import (
    ResolvedCompletionTarget,
)
from tracecat.agent.llm import (
    complete as llm_complete,
)
from tracecat.agent.llm import (
    complete_with_target as llm_complete_with_target,
)
from tracecat.auth.types import Role

TITLE_MAX_WORDS = 8
TITLE_MAX_CHARS = 60
BROKEN_TITLE_MIN_CHARS = 5
BROKEN_TITLE_MIN_WORDS = 2
TITLE_GEN_TIMEOUT_SECONDS = 15.0
TITLE_PROMPT_MAX_CHARS = 2000
# Reasoning models share max_tokens/max_completion_tokens across internal
# reasoning and visible output; a small cap like 30 is exhausted by reasoning
# before any title text is emitted. Non-reasoning models still stop naturally
# after a few tokens.
TITLE_GEN_MAX_TOKENS = 1024

_DEFAULT_TITLE_PATTERN = re.compile(
    r"^(?:chat(?:\s+\d+)?|new\s+chat(?:\s*[-–—:].*)?|slack\s+thread)$",
    re.IGNORECASE,
)

_SYSTEM_PROMPT = (
    "Generate a concise chat title from the user's first message.\n"
    "Rules:\n"
    "- Return plain text only.\n"
    "- No quotes, markdown, or trailing punctuation.\n"
    "- Use 2 to 8 words and at most 60 characters.\n"
    "- Capture the user's intent clearly."
)


def is_broken_session_title(title: str | None) -> bool:
    """Return True when a session title is a placeholder or too short to be meaningful.

    Matches empty titles, default placeholders (``Chat``, ``Chat {N}``,
    ``New Chat``, ``New Chat - ...``, ``Slack thread``), titles shorter than
    ``BROKEN_TITLE_MIN_CHARS`` characters, and single-word titles (e.g. ``As``).
    """
    if title is None:
        return True
    normalized = " ".join(title.split())
    if not normalized:
        return True
    if _DEFAULT_TITLE_PATTERN.match(normalized):
        return True
    if len(normalized) < BROKEN_TITLE_MIN_CHARS:
        return True
    return len(normalized.split()) < BROKEN_TITLE_MIN_WORDS


def sanitize_session_title(raw_title: str) -> str | None:
    """Sanitize and constrain model output for session title use."""
    normalized = " ".join(raw_title.replace("\r", " ").replace("\n", " ").split())
    if not normalized:
        return None

    quote_chars = "\"'`“”‘’"
    # Strip paired surrounding quotes repeatedly (e.g., '"title"').
    while (
        len(normalized) >= 2
        and normalized[0] in quote_chars
        and normalized[-1] in quote_chars
    ):
        normalized = normalized[1:-1].strip()
        if not normalized:
            return None

    words = normalized.split()
    if len(words) > TITLE_MAX_WORDS:
        normalized = " ".join(words[:TITLE_MAX_WORDS])

    if len(normalized) > TITLE_MAX_CHARS:
        normalized = normalized[:TITLE_MAX_CHARS].rstrip()

    return normalized or None


def fallback_session_title(user_prompt: str) -> str | None:
    """Build a plain truncated title from the first usable line of ``user_prompt``."""
    for line in user_prompt.splitlines():
        if (candidate := sanitize_session_title(line)) and not is_broken_session_title(
            candidate
        ):
            return candidate
    return None


async def generate_session_title_with_target(
    *,
    user_prompt: str,
    target: ResolvedCompletionTarget,
    role: Role,
    agent_session_id: uuid.UUID,
    timeout_seconds: float = TITLE_GEN_TIMEOUT_SECONDS,
) -> str | None:
    """Generate a sanitized session title using a pre-resolved LLM target.

    Holds no database session during the provider call; callers should release
    theirs first. Passthrough usage is then recorded in a short session of its own.
    """
    prompt = user_prompt.strip()
    if not prompt:
        return None
    raw = await llm_complete_with_target(
        target=target,
        prompt=f"User message:\n{prompt[:TITLE_PROMPT_MAX_CHARS]}",
        system_prompt=_SYSTEM_PROMPT,
        role=role,
        agent_session_id=agent_session_id,
        max_tokens=TITLE_GEN_MAX_TOKENS,
        timeout_seconds=timeout_seconds,
    )
    return sanitize_session_title(raw) if raw else None


async def generate_session_title(
    *,
    user_prompt: str,
    session: AsyncSession,
    role: Role,
    agent_session_id: uuid.UUID,
    timeout_seconds: float = TITLE_GEN_TIMEOUT_SECONDS,
) -> str | None:
    prompt = user_prompt.strip()
    if not prompt:
        return None
    raw = await llm_complete(
        prompt=f"User message:\n{prompt[:TITLE_PROMPT_MAX_CHARS]}",
        system_prompt=_SYSTEM_PROMPT,
        session=session,
        role=role,
        agent_session_id=agent_session_id,
        max_tokens=TITLE_GEN_MAX_TOKENS,
        timeout_seconds=timeout_seconds,
    )
    return sanitize_session_title(raw) if raw else None
