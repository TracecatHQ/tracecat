"""API schemas for searching agent sessions."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from tracecat.agent.channels.schemas import SessionChannelThread
from tracecat.agent.session.types import (
    AgentSessionItemStatus,
    AgentSessionItemType,
    AgentSessionStatusGroup,
)
from tracecat.triggers.enums import TriggerKind


class TriggerSummary(BaseModel):
    """Summary of the trigger that started an ``agent_preset`` session.

    ``id``, ``name``, and ``kind`` are populated only when the trigger exists
    in the caller's workspace and the caller can read it; otherwise all three
    are ``None``.
    """

    id: uuid.UUID | None = Field(
        default=None,
        description="Trigger ID, or None if the trigger cannot be read in this workspace",
    )
    name: str | None = Field(
        default=None,
        description="Trigger name, or None if the trigger cannot be read in this workspace",
    )
    kind: TriggerKind | str | None = Field(
        default=None,
        description="Trigger kind, or None if the trigger cannot be read in this workspace",
    )


class WorkflowSummary(BaseModel):
    """Summary of a workflow for session item context."""

    id: uuid.UUID = Field(..., description="Workflow ID")
    title: str = Field(..., description="Workflow title")
    alias: str | None = Field(default=None, description="Workflow alias")
    wf_exec_id: str | None = Field(
        default=None,
        description=(
            "Execution ID of the workflow run that last started a turn on the "
            "session; None for sessions recorded before runs were tracked"
        ),
    )


class UserSummary(BaseModel):
    """Summary of a user for session item context."""

    id: uuid.UUID = Field(..., description="User ID")
    email: str = Field(..., description="User email")
    first_name: str | None = Field(default=None, description="User first name")
    last_name: str | None = Field(default=None, description="User last name")


class AgentSessionSearchItem(BaseModel):
    """One session in a session search result."""

    id: uuid.UUID = Field(..., description="Session ID")
    type: AgentSessionItemType = Field(..., description="Type of item")
    title: str = Field(..., description="Display title")
    preview: str = Field(..., description="Preview text")
    status: AgentSessionItemStatus = Field(..., description="Item status")
    status_group: AgentSessionStatusGroup = Field(
        ..., description="Display status, as accepted by the status filter"
    )
    unread: bool = Field(..., description="Whether the item is unread")
    created_at: datetime = Field(..., description="Creation timestamp")
    updated_at: datetime = Field(..., description="Last update timestamp")
    workflow: WorkflowSummary | None = Field(
        default=None, description="Associated workflow"
    )
    trigger: TriggerSummary | None = Field(
        default=None,
        description=(
            "Trigger that started the agent_preset session when the caller has "
            "trigger:read; id, name, and kind are set only when the caller can "
            "read that trigger in this workspace and are None otherwise"
        ),
    )
    created_by: UserSummary | None = Field(
        default=None,
        description="User who created the source entity (None for automation-initiated items)",
    )
    source_id: uuid.UUID = Field(..., description="ID of the source entity")
    source_type: str = Field(
        ..., description="Type of source entity (e.g., agent_session)"
    )
    metadata: dict[str, Any] | None = Field(
        default=None, description="Type-specific metadata"
    )
    channel_thread: SessionChannelThread | None = Field(
        default=None,
        description="The channel of the session's linked provider thread, if any",
    )


class AgentSessionPendingCount(BaseModel):
    """Count of sessions waiting on an approval."""

    count: int = Field(
        ..., ge=0, description="Number of sessions with a pending approval"
    )
