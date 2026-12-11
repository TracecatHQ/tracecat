"""Write each agent's reasoning effort level into its Anthropic Messages requests.

Claude Code sends thinking flags only in the shapes its CLI knows: it has no
minimal effort and keeps its default effort when thinking is off. The host-side
proxy knows each agent's resolved level, so it restates the level on every
request that asks for thinking, in the Anthropic-native fields: ``thinking`` and
``output_config.effort``.
"""

from __future__ import annotations

from enum import Enum, auto
from typing import Any

from tracecat.agent.catalog.enums import ReasoningLevel

# Anthropic rejects a thinking budget below this.
_MIN_THINKING_BUDGET_TOKENS = 1024
# LiteLLM's default thinking budget per effort, for Claude models the CLI sends
# a budget to instead of an effort.
_THINKING_BUDGET_TOKENS = {
    ReasoningLevel.MINIMAL: 1024,
    ReasoningLevel.LOW: 1024,
    ReasoningLevel.MEDIUM: 2048,
    ReasoningLevel.HIGH: 4096,
    ReasoningLevel.XHIGH: 8192,
    ReasoningLevel.MAX: 16384,
}


class StripReasoning(Enum):
    """Drops a request's reasoning fields, so the provider's own default applies."""

    FIELDS = auto()


type ForwardReasoning = ReasoningLevel | StripReasoning
"""Reasoning the host proxy writes into one agent's Messages requests."""


def with_reasoning_level(
    data: dict[str, Any], level: ReasoningLevel, *, to_gateway: bool
) -> dict[str, Any]:
    """Return a Messages request body that asks for ``level``.

    Args:
        data: Request body the agent runtime sent.
        level: The agent's resolved reasoning effort level.
        to_gateway: Whether the request goes to Tracecat's gateway, which reads
            minimal and sends each model the level as its own parameter. Other
            upstreams read only Anthropic's efforts, which start at low.
    """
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
        and budget_ceiling < _MIN_THINKING_BUDGET_TOKENS
    ):
        # A budget must sit below max_tokens, so too small an output limit leaves none.
        forwarded["thinking"] = {"type": "disabled"}
    elif thinking.get("type") == "enabled":
        # A runtime sends a budget to models it knows take no effort; the gateway
        # reads the effort for models that do and drops it for Claude.
        budget = _THINKING_BUDGET_TOKENS[level]
        if budget_ceiling is not None:
            budget = min(budget, budget_ceiling)
        forwarded["thinking"] = {**thinking, "budget_tokens": budget}
        if to_gateway:
            output_config["effort"] = level.value
    else:
        thinking.pop("budget_tokens", None)
        forwarded["thinking"] = {**thinking, "type": "adaptive"}
        output_config["effort"] = (
            ReasoningLevel.LOW.value
            if not to_gateway and level == ReasoningLevel.MINIMAL
            else level.value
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


def fit_thinking_budget_to_max_tokens(data: dict[str, Any]) -> None:
    """Lower a thinking budget below ``max_tokens``, or turn thinking off when none fits."""
    max_tokens = data.get("max_tokens")
    match data.get("thinking"):
        case {"type": "enabled", "budget_tokens": int(budget)} as thinking if (
            isinstance(max_tokens, int) and budget >= max_tokens
        ):
            data["thinking"] = (
                {"type": "disabled"}
                if max_tokens - 1 < _MIN_THINKING_BUDGET_TOKENS
                else {**thinking, "budget_tokens": max_tokens - 1}
            )
        case _:
            pass


def keep_only_output_config_effort(data: dict[str, Any]) -> None:
    """Trim ``output_config`` to its effort, the one key non-Anthropic routes read."""
    match data.get("output_config"):
        case {"effort": effort}:
            data["output_config"] = {"effort": effort}
        case _:
            data.pop("output_config", None)
