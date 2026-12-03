"""API schemas for change sets."""

from __future__ import annotations

import uuid

from pydantic import Field

from tracecat.change_sets.enums import ChangeActorType
from tracecat.core.schemas import Schema


class ChangeSetRead(Schema):
    """Who made a change: what chose the value, and on whose behalf."""

    actor_type: ChangeActorType = Field(
        ...,
        description=(
            "What chose the value: user, agent, external_agent, workflow, "
            "service_account or system. Changes recorded before actors were "
            "tracked read as user when they had a user_id (even if a workflow "
            "or agent made them), otherwise unknown."
        ),
    )
    actor_name: str | None = Field(
        default=None,
        description=(
            "Current display name of an agent (preset name, or session title "
            "for the session's owner), workflow or service account actor. "
            "Looked up when read, so it follows renames. Null for people, "
            "deleted actors, and viewers without agent:read, workflow:read "
            "or service account read access."
        ),
    )
    actor_id: uuid.UUID | None = Field(
        default=None,
        description="User, agent session, workflow or service account ID.",
    )
    on_behalf_of_user_id: uuid.UUID | None = Field(
        default=None,
        description="The person whose authority the change ran under, if any.",
    )
    wf_exec_id: str | None = Field(
        default=None,
        description=(
            "Execution of the run that made the change (workflow actors) or that "
            "started the agent session (agent actors)."
        ),
    )
    agent_session_id: uuid.UUID | None = Field(
        default=None, description="Agent session that made the change."
    )
    agent_preset_id: uuid.UUID | None = Field(
        default=None, description="Agent preset the session used at the time."
    )
    agent_preset_version_id: uuid.UUID | None = Field(
        default=None, description="Agent preset version the session used at the time."
    )
    tool_call_id: str | None = Field(
        default=None, description="The agent tool call that made the change."
    )
