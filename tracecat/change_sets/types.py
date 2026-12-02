"""Domain types for change sets."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from tracecat.change_sets.enums import ChangeActorType, ChangeChannel


@dataclass(frozen=True, slots=True)
class ResolvedActor:
    """Who made a change, worked out from a request's verified identity."""

    actor_type: ChangeActorType
    actor_id: uuid.UUID | None
    on_behalf_of_user_id: uuid.UUID | None
    channel: ChangeChannel
    wf_id: str | None = None
    wf_exec_id: str | None = None
    agent_session_id: uuid.UUID | None = None
    tool_call_id: str | None = None
