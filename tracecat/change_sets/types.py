"""Domain types for change sets."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from tracecat.change_sets.enums import ChangeActorType, ChangeChannel


@dataclass(frozen=True, slots=True)
class AgentSessionDetails:
    """What a change set copies from the agent session that made a change."""

    agent_preset_id: uuid.UUID | None
    agent_preset_version_id: uuid.UUID | None
    source_wf_exec_id: str | None
    """The workflow run that started the session's current turn, if any."""


@dataclass(frozen=True, slots=True)
class ResolvedActor:
    """Who made a change, worked out from a request's verified identity.

    Field names match the ``ChangeSet`` columns they are stored in.
    """

    actor_type: ChangeActorType
    actor_id: uuid.UUID | None
    on_behalf_of_user_id: uuid.UUID | None
    channel: ChangeChannel
    wf_id: str | None = None
    wf_exec_id: str | None = None
    agent_session_id: uuid.UUID | None = None
    agent_preset_id: uuid.UUID | None = None
    agent_preset_version_id: uuid.UUID | None = None
    tool_call_id: str | None = None
