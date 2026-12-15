"""Claude Code options that send a reasoning effort level through the LLM gateway."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast, get_args

from claude_agent_sdk.types import EffortLevel, ThinkingConfig

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    DEFAULT_REASONING_EFFORT,
    reads_anthropic_thinking,
)

# Levels the CLI's ``--effort`` takes; the effort, not the budget, sets the depth.
_CLAUDE_EFFORT_LEVELS = frozenset(ReasoningLevel(v) for v in get_args(EffortLevel))
# Turns thinking on; the host proxy sets each level's budget or effort.
_CLAUDE_THINKING_BUDGET_TOKENS = 1024


@dataclass(frozen=True, slots=True)
class ClaudeCodeReasoningOptions:
    """Claude SDK options that carry one reasoning effort level.

    ``None`` passes no flag, so the CLI's own default applies.
    """

    thinking: ThinkingConfig | None = None
    effort: EffortLevel | None = None


def claude_code_reasoning_levels(
    *, model_provider: str, model_name: str
) -> frozenset[ReasoningLevel]:
    """Levels Claude Code can send for the model its requests reach."""
    if reads_anthropic_thinking(model_provider=model_provider, model_name=model_name):
        # The CLI has no minimal effort and falls back to high.
        return _CLAUDE_EFFORT_LEVELS | {ReasoningLevel.OFF}
    return frozenset(ReasoningLevel)


def claude_code_thinking_level(
    levels: Sequence[ReasoningLevel | None],
) -> ReasoningLevel:
    """Return the level that sets the CLI's process-wide thinking flags for a session.

    ``None`` defaults to ``DEFAULT_REASONING_EFFORT`` (medium). The first level
    that thinks wins, else off.
    """
    resolved = [level or DEFAULT_REASONING_EFFORT for level in levels]
    return next(
        (level for level in resolved if level != ReasoningLevel.OFF),
        ReasoningLevel.OFF,
    )


def claude_code_effort(level: ReasoningLevel | None) -> EffortLevel | None:
    """Return the CLI ``--effort`` value for ``level``, or ``None`` if it has none."""
    if level is None or level not in _CLAUDE_EFFORT_LEVELS:
        return None
    # _CLAUDE_EFFORT_LEVELS is built from get_args(EffortLevel), so level.value is valid.
    return cast(EffortLevel, level.value)


def claude_code_reasoning_options(
    level: ReasoningLevel | None, *, model_provider: str, model_name: str
) -> ClaudeCodeReasoningOptions:
    """Return the Claude SDK options that send ``level`` for the model requests reach.

    The host LLM proxy restates the level on each request, including the
    minimal and off levels the CLI cannot express for every model. ``None``
    defaults to ``DEFAULT_REASONING_EFFORT`` (medium).
    """
    effective = level or DEFAULT_REASONING_EFFORT
    effort = claude_code_effort(effective)
    if effective == ReasoningLevel.OFF:
        return ClaudeCodeReasoningOptions(thinking={"type": "disabled"})
    if reads_anthropic_thinking(model_provider=model_provider, model_name=model_name):
        return ClaudeCodeReasoningOptions(
            thinking={
                "type": "enabled",
                "budget_tokens": _CLAUDE_THINKING_BUDGET_TOKENS,
            },
            effort=effort,
        )
    return ClaudeCodeReasoningOptions(thinking={"type": "adaptive"}, effort=effort)
