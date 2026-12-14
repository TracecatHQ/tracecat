"""Attach each agent's reasoning effort level to outgoing Anthropic Messages requests.

Gateway-bound requests carry the resolved level in one explicit ``reasoning_effort``
field so the gateway owns the single level-to-provider parameter mapping. Direct
passthrough requests rewrite into Anthropic-native ``thinking`` and
``output_config.effort`` fields via the shared helper in ``catalog/reasoning.py``.
"""

from __future__ import annotations

from typing import Any

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    apply_claude_reasoning_level,
    claude_thinking_mode,
)


def _is_non_thinking_side_request(data: dict[str, Any], level: ReasoningLevel) -> bool:
    """Side requests (such as title or forced web search) omit or disable thinking; leave them untouched."""
    if level == ReasoningLevel.OFF:
        return False
    sent_thinking = data.get("thinking")
    thinking = sent_thinking if isinstance(sent_thinking, dict) else {}
    return thinking.get("type") not in {"adaptive", "enabled"}


def with_gateway_reasoning_level(
    data: dict[str, Any], level: ReasoningLevel
) -> dict[str, Any]:
    """Attach ``level`` as one explicit ``reasoning_effort`` field for the gateway."""
    forwarded = dict(data)
    forwarded.pop("reasoning_effort", None)
    if _is_non_thinking_side_request(data, level):
        return forwarded
    forwarded["reasoning_effort"] = level.value
    return forwarded


def with_reasoning_level(
    data: dict[str, Any],
    level: ReasoningLevel,
    *,
    provider: str,
    model: str,
) -> dict[str, Any]:
    """Rewrite a direct passthrough Messages request body to ask for ``level``."""
    if _is_non_thinking_side_request(data, level):
        forwarded = dict(data)
        forwarded.pop("reasoning_effort", None)
        return forwarded
    mode = claude_thinking_mode(model, provider)
    return apply_claude_reasoning_level(data, level, mode=mode)
