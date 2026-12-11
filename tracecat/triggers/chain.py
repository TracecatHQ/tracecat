"""The trigger chain: the triggers that led, one after another, to a run.

A trigger's run can cause an event that fires another trigger, whose run can
cause another event, and so on. The chain is the ordered list of the IDs of
the triggers on that path, oldest first. A run that no trigger started has an
empty chain, and so has an event from outside Tracecat (an object storage
notification, a webhook call, a schedule).

The dispatcher writes a run's chain as the event's chain plus the firing
trigger. It travels on workflow run arguments and run context (child
workflows inherit it), on the executor token an action's API calls carry, and
on agent sessions. A trigger kind whose events come from inside Tracecat reads
it when it writes an event, and ``DurableAgentWorkflow`` checks whether a run's
chain is non-empty to keep trigger-started runs on uncapped prep retries.

This module only imports pydantic, so low-level schemas can use the type.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Annotated

from pydantic import Field

TRIGGER_CHAIN_MAX_LENGTH = 10
"""Most triggers a chain can hold. It bounds every payload that carries one
(about 400 bytes in a token); a longer chain fails validation."""

type TriggerChain = Annotated[
    list[uuid.UUID], Field(max_length=TRIGGER_CHAIN_MAX_LENGTH)
]
"""Trigger IDs, oldest first. Empty when no trigger led to the run."""


class TriggerChainTooLongError(ValueError):
    """Appending a trigger would take the chain past its maximum length."""


def extend_trigger_chain(
    chain: Sequence[uuid.UUID], trigger_id: uuid.UUID
) -> list[uuid.UUID]:
    """The chain of a run a trigger starts: the event's chain, then the trigger.

    Raises:
        TriggerChainTooLongError: The chain already holds the maximum.
    """
    if len(chain) >= TRIGGER_CHAIN_MAX_LENGTH:
        raise TriggerChainTooLongError(
            f"A trigger chain holds at most {TRIGGER_CHAIN_MAX_LENGTH} triggers"
        )
    return [*chain, trigger_id]
