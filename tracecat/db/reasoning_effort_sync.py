"""Keep the deprecated ``enable_thinking`` column in step with ``reasoning_effort``.

Older app versions still read ``enable_thinking`` during the rollout; the
contract migration drops the column and this module.
"""

from __future__ import annotations

from sqlalchemy import event

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.db.models import AgentPreset, AgentPresetVersion


def _sync_enable_thinking(
    target: AgentPreset | AgentPresetVersion,
    value: str | None,
    _old_value: object,
    _initiator: object,
) -> ReasoningLevel | None:
    level = None if value is None else ReasoningLevel(value)
    # The model's default counts as on, the flag's old default.
    target.enable_thinking = level != ReasoningLevel.OFF
    return level


for _model in (AgentPreset, AgentPresetVersion):
    event.listen(_model.reasoning_effort, "set", _sync_enable_thinking, retval=True)
