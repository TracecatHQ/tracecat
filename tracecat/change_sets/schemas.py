"""API schemas for change sets."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import Field

from tracecat.auth.schemas import UserRead
from tracecat.change_sets.enums import ChangeActorType, ChangeVia, OverrideKind
from tracecat.core.schemas import Schema
from tracecat.pagination import CursorPaginatedResponse


class ChangeSetRead(Schema):
    """Who made a change, and how."""

    actor_type: ChangeActorType = Field(
        ...,
        description=(
            "Who made the change: user, agent, service_account or system. "
            "Changes recorded before actors were tracked read as user when "
            "they had a user_id (even if a workflow or agent made them), "
            "otherwise unknown; via is workflow when they recorded a run."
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
    agent_preset_id: uuid.UUID | None = Field(
        default=None, description="Agent preset the session used at the time."
    )
    agent_preset_version_id: uuid.UUID | None = Field(
        default=None, description="Agent preset version the session used at the time."
    )
    tool_call_id: str | None = Field(
        default=None, description="The agent tool call that made the change."
    )


class OverriddenChangeRead(Schema):
    """The change an override replaced, made by an agent or via a workflow."""

    id: uuid.UUID = Field(..., description="The replaced change line.")
    old: Any = Field(
        default=None,
        description=(
            "The value before it, in the same shape as value. Null when there "
            "was none, for example when it created the case or inserted the row."
        ),
    )
    value: Any = Field(
        default=None,
        description=(
            "The value it set: the field's value for a case, or the values of "
            "the overridden columns for a table row. Null if it cleared it."
        ),
    )
    created_at: datetime
    actor: ChangeSetRead = Field(..., description="Who made it, and how.")


class OverrideRead(Schema):
    """A person's direct change that replaced a value an agent or a workflow set."""

    id: uuid.UUID = Field(..., description="The person's change line.")
    kind: OverrideKind
    case_id: uuid.UUID | None = Field(default=None, description="For a case.")
    field_key: str | None = Field(
        default=None,
        description=(
            "For a case, the field: status, severity, field:<ref>, "
            "tag:<tag_id> and so on (the keys of case change lines)."
        ),
    )
    table_id: uuid.UUID | None = Field(default=None, description="For a table row.")
    row_id: uuid.UUID | None = Field(default=None, description="For a table row.")
    columns: list[str] | None = Field(
        default=None,
        description=(
            "For a table row, the columns the person changed (for a delete, "
            "every column) whose previous change was the replaced one."
        ),
    )
    old: Any = Field(
        default=None,
        description=(
            "Value before the person's change: the field's value, or for a "
            "table row the changed columns (the whole row for a delete)."
        ),
    )
    new: Any = Field(
        default=None,
        description=(
            "Value after it: the field's value, or for a table row the "
            "changed columns (null for a delete)."
        ),
    )
    created_at: datetime = Field(..., description="When the person changed it.")
    actor: ChangeSetRead = Field(..., description="The person who changed it.")
    overridden: OverriddenChangeRead


class OverrideListRead(CursorPaginatedResponse[OverrideRead]):
    """A page of overrides, newest first, with the people they name."""

    users: list[UserRead] = Field(
        default_factory=list,
        description="The people the page's actors name, by user ID.",
    )


class OverrideRecord(Schema):
    """One override as a dataset record: the value before, the agent's, and the person's.

    ``GET /overrides/export`` streams these as NDJSON and the
    ``export_overrides`` MCP tool returns them in pages. The overridden
    change is usually an agent's, and the ``agent_*`` fields describe whoever
    made it. For a change made via a workflow, ``agent_actor_type`` is whoever
    the workflow ran as (user, service_account or system), ``agent_via`` is
    ``workflow`` and ``wf_exec_id`` is the run; ``agent_preset_id``,
    ``agent_preset_version_id``, ``agent_session_id``, ``tool_call_id`` and
    ``transcript_url`` are null. For an external MCP client,
    ``agent_actor_type`` is ``agent`` and ``agent_via`` is ``mcp``, and the
    same five fields are null.
    """

    kind: OverrideKind
    override_id: uuid.UUID = Field(..., description="The person's change line.")
    overridden_id: uuid.UUID = Field(
        ..., description="The agent's (or workflow's) change line."
    )
    case_id: uuid.UUID | None = Field(default=None, description="For a case.")
    field_key: str | None = Field(
        default=None, description="For a case, the field (a case change line key)."
    )
    table_id: uuid.UUID | None = Field(default=None, description="For a table row.")
    row_id: uuid.UUID | None = Field(default=None, description="For a table row.")
    columns: list[str] | None = Field(
        default=None,
        description=(
            "For a table row, the overridden columns. The three values below "
            "hold only these columns."
        ),
    )
    before_value: Any = Field(
        default=None,
        description="The value before the agent changed it. Null if there was none.",
    )
    agent_value: Any = Field(default=None, description="The value the agent set.")
    human_value: Any = Field(
        default=None,
        description="The value the person set. Null if they cleared it or deleted the row.",
    )
    agent_changed_at: datetime
    human_changed_at: datetime
    agent_actor_type: ChangeActorType = Field(
        ...,
        description=(
            "Who made the overridden change: agent, or for a change made via "
            "a workflow, whoever the workflow ran as."
        ),
    )
    agent_via: ChangeVia | None = Field(
        default=None,
        description="How: workflow, mcp (an external MCP client), or null for directly.",
    )
    agent_preset_id: uuid.UUID | None = None
    agent_preset_version_id: uuid.UUID | None = None
    agent_session_id: uuid.UUID | None = Field(
        default=None,
        description="The agent session. Null for MCP clients, which have none.",
    )
    tool_call_id: str | None = Field(
        default=None, description="The agent tool call that made the change."
    )
    wf_exec_id: str | None = Field(
        default=None,
        description=(
            "The run the change was made via, or for an agent the run that "
            "started its session."
        ),
    )
    transcript_url: str | None = Field(
        default=None,
        description=(
            "App-relative link to the agent session's transcript. Null without "
            "a session."
        ),
    )
    human_user_id: uuid.UUID | None = Field(
        default=None, description="The person who overrode the change."
    )
