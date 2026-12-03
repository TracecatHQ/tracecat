"""API schemas for change sets."""

from __future__ import annotations

import uuid

from pydantic import Field

from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.core.schemas import Schema


class ChangeSetRead(Schema):
    """Who made a change, and how."""

    actor_type: ChangeActorType = Field(
        ...,
        description=(
            "Who made the change: user, agent, service_account or system. "
            "Changes recorded before actors were tracked read as user when "
            "they had a user_id (even if a workflow or agent made them), "
            "otherwise unknown."
        ),
    )
    actor_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "User, agent session or service account ID. Null for system and "
            "for agents with no Tracecat session (MCP clients)."
        ),
    )
    actor_name: str | None = Field(
        default=None,
        description=(
            "Current name of an agent (preset name, or session title for the "
            "session's owner) or service account actor. Looked up when read, "
            "so it follows renames. Null for people, deleted actors, and "
            "viewers without agent:read or service account read access."
        ),
    )
    on_behalf_of_user_id: uuid.UUID | None = Field(
        default=None,
        description="For an agent, the person whose authority it acted under.",
    )
    via: ChangeVia | None = Field(
        default=None,
        description=(
            "How the actor made the change: workflow (a workflow action "
            "running as the actor), mcp (an external MCP client), or null "
            "for directly."
        ),
    )
    wf_id: uuid.UUID | None = Field(
        default=None, description="Workflow the change was made via."
    )
    wf_title: str | None = Field(
        default=None,
        description=(
            "Current title of that workflow, looked up when read. Null "
            "without workflow:read."
        ),
    )
    wf_exec_id: str | None = Field(
        default=None,
        description=(
            "Execution of the run the change was made via, or for an agent "
            "the run that started its session."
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
