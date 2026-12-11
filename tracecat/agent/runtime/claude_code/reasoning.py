"""Claude Code options that send a reasoning effort level through the LLM gateway."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast, get_args

from claude_agent_sdk.types import EffortLevel, ThinkingConfig

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import reads_anthropic_thinking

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
) -> ReasoningLevel | None:
    """Return the level that sets the CLI's process-wide thinking flags for a session.

    The first level that thinks wins, else off. An agent without a level keeps the
    CLI's own default instead of off, so ``None`` means the CLI gets no flags.
    """
    return next(
        (level for level in levels if level not in (None, ReasoningLevel.OFF)),
        None if None in levels else ReasoningLevel.OFF,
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
    sends neither thinking nor effort.
    """
    if level is None:
        return ClaudeCodeReasoningOptions()
    effort = claude_code_effort(level)
    if level == ReasoningLevel.OFF:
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
