"""Attach each agent's reasoning effort level to outgoing Anthropic Messages requests.

Gateway-bound requests carry the resolved level in one explicit ``reasoning_effort``
field so the gateway owns the single level-to-provider parameter mapping. Direct
passthrough requests rewrite into Anthropic-native ``thinking`` and
``output_config.effort`` fields, since passthrough upstreams read Anthropic syntax.
"""

from __future__ import annotations

from enum import Enum, auto
from typing import Any

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    MIN_THINKING_BUDGET_TOKENS,
    THINKING_BUDGET_TOKENS,
)


class StripReasoning(Enum):
    """Drops a request's reasoning fields, so the provider's own default applies."""

    FIELDS = auto()


type ForwardReasoning = ReasoningLevel | StripReasoning
"""Reasoning the host proxy writes into one agent's Messages requests."""


def with_gateway_reasoning_level(
    data: dict[str, Any], level: ReasoningLevel
) -> dict[str, Any]:
    """Attach ``level`` as one explicit ``reasoning_effort`` field for the gateway."""
    forwarded = dict(data)
    forwarded.pop("reasoning_effort", None)
    sent_thinking = data.get("thinking")
    thinking = sent_thinking if isinstance(sent_thinking, dict) else {}
    if level != ReasoningLevel.OFF and thinking.get("type") not in {
        "adaptive",
        "enabled",
    }:
        # Side requests such as a forced web search turn thinking off; it stays off.
        return forwarded
    forwarded["reasoning_effort"] = level.value
    return forwarded


def with_reasoning_level(data: dict[str, Any], level: ReasoningLevel) -> dict[str, Any]:
    """Rewrite a direct passthrough Messages request body to ask for ``level``."""
    forwarded = dict(data)
    forwarded.pop("reasoning_effort", None)
    sent_thinking = data.get("thinking")
    thinking = dict(sent_thinking) if isinstance(sent_thinking, dict) else {}
    if level != ReasoningLevel.OFF and thinking.get("type") not in {
        "adaptive",
        "enabled",
    }:
        # Side requests such as a forced web search turn thinking off; it stays off.
        return forwarded
    output_config = _without_effort(data.get("output_config"))
    max_tokens = data.get("max_tokens")
    budget_ceiling = max_tokens - 1 if isinstance(max_tokens, int) else None
    if level == ReasoningLevel.OFF or (
        thinking.get("type") == "enabled"
        and budget_ceiling is not None
        and budget_ceiling < MIN_THINKING_BUDGET_TOKENS
    ):
        # A budget must sit below max_tokens, so too small an output limit leaves none.
        forwarded["thinking"] = {"type": "disabled"}
    elif thinking.get("type") == "enabled":
        budget = THINKING_BUDGET_TOKENS[level]
        if budget_ceiling is not None:
            budget = min(budget, budget_ceiling)
        forwarded["thinking"] = {**thinking, "budget_tokens": budget}
    else:
        thinking.pop("budget_tokens", None)
        forwarded["thinking"] = {**thinking, "type": "adaptive"}
        # Anthropic upstreams start at low; clamp minimal up to low on passthrough.
        output_config["effort"] = (
            ReasoningLevel.LOW.value if level == ReasoningLevel.MINIMAL else level.value
        )
    if output_config:
        forwarded["output_config"] = output_config
    else:
        forwarded.pop("output_config", None)
    return forwarded


def without_reasoning_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Return a Messages request body without thinking or effort.

    The CLI's default thinking reads as high on non-Claude models, so a request
    without these fields leaves the provider's own default.
    """
    forwarded = dict(data)
    forwarded.pop("thinking", None)
    forwarded.pop("reasoning_effort", None)
    if output_config := _without_effort(data.get("output_config")):
        forwarded["output_config"] = output_config
    else:
        forwarded.pop("output_config", None)
    return forwarded


def _without_effort(output_config: object) -> dict[str, Any]:
    """Return a copy of ``output_config`` without its effort, empty if not an object."""
    if not isinstance(output_config, dict):
        return {}
    return {key: value for key, value in output_config.items() if key != "effort"}


def keep_only_output_config_effort(data: dict[str, Any]) -> None:
    """Trim ``output_config`` to its effort, the one key non-Anthropic routes read."""
    match data.get("output_config"):
        case {"effort": effort}:
            data["output_config"] = {"effort": effort}
        case _:
            data.pop("output_config", None)
