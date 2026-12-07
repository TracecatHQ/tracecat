"""Claude Code options that send a reasoning effort level through the LLM gateway."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

from claude_agent_sdk.types import EffortLevel, ThinkingConfig

from tracecat.agent.catalog.enums import ReasoningLevel

# Levels the CLI's ``--effort`` takes; the effort, not the budget, sets the depth.
_CLAUDE_EFFORT_LEVELS = frozenset(
    {
        ReasoningLevel.LOW,
        ReasoningLevel.MEDIUM,
        ReasoningLevel.HIGH,
        ReasoningLevel.XHIGH,
        ReasoningLevel.MAX,
    }
)
# Turns thinking on; the host proxy sets each level's budget or effort.
_CLAUDE_THINKING_BUDGET_TOKENS = 1024


@dataclass(frozen=True, slots=True)
class ClaudeCodeReasoningOptions:
    """Claude SDK options that carry one reasoning effort level."""

    thinking: ThinkingConfig
    effort: EffortLevel | None = None


def is_claude_model(*, model_provider: str, model_name: str) -> bool:
    """Whether the gateway forwards Claude Code's native thinking params."""
    # Mirrors LiteLLM's Claude-family check for /v1/messages translation.
    return model_provider == "anthropic" or "claude" in model_name.lower()


def claude_code_reasoning_levels(
    *, model_provider: str, model_name: str
) -> frozenset[ReasoningLevel]:
    """Levels Claude Code can send for the model."""
    if is_claude_model(model_provider=model_provider, model_name=model_name):
        # The CLI has no minimal effort and falls back to high.
        return _CLAUDE_EFFORT_LEVELS | {ReasoningLevel.OFF}
    return frozenset(ReasoningLevel)


def claude_code_effort(level: ReasoningLevel) -> EffortLevel | None:
    """Return the CLI ``--effort`` value for ``level``, or ``None`` if it has none."""
    return cast(EffortLevel, level.value) if level in _CLAUDE_EFFORT_LEVELS else None


def claude_code_reasoning_options(
    level: ReasoningLevel, *, model_provider: str, model_name: str
) -> ClaudeCodeReasoningOptions:
    """Return the Claude SDK options that send ``level`` for the model.

    The host LLM proxy restates the level on each request, including the
    minimal and off levels the CLI cannot express for every model.
    """
    effort = claude_code_effort(level)
    if level == ReasoningLevel.OFF:
        return ClaudeCodeReasoningOptions(thinking={"type": "disabled"})
    if is_claude_model(model_provider=model_provider, model_name=model_name):
        return ClaudeCodeReasoningOptions(
            thinking={
                "type": "enabled",
                "budget_tokens": _CLAUDE_THINKING_BUDGET_TOKENS,
            },
            effort=effort,
        )
    return ClaudeCodeReasoningOptions(thinking={"type": "adaptive"}, effort=effort)
