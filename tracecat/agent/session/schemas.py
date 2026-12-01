"""Pydantic schemas for agent session API."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from tracecat.agent.adapter.vercel import UIMessage
from tracecat.agent.backends.types import PendingMessageType
from tracecat.agent.channel_bots.schemas import SessionChannelThread
from tracecat.agent.channel_notifier import ChannelDestination, ChannelDestinationRef
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.subagents import ResolvedAgentsConfig
from tracecat.artifacts.schemas import Artifact


class AgentSessionCreate(BaseModel):
    """Request schema for creating an agent session."""

    id: uuid.UUID | None = Field(
        default=None,
        description="Session ID. If not provided, service generates one.",
    )
    spawned_by_session_id: uuid.UUID | None = Field(
        default=None, description="Session that spawned this fresh child"
    )
    # Metadata fields
    title: str = Field(
        default="New Chat",
        description="Human-readable title for the session",
        min_length=1,
        max_length=200,
    )
    created_by: uuid.UUID | None = Field(
        default=None,
        description="User who created this session",
    )
    entity_type: AgentSessionEntity = Field(
        ...,
        description="Type of entity this session is associated with",
    )
    entity_id: uuid.UUID = Field(
        ...,
        description="ID of the associated entity",
    )
    tools: list[str] | None = Field(
        default=None,
        description="Extra tools added to this session alongside entity defaults",
    )
    mcp_integrations: list[str] | None = Field(
        default=None,
        description="MCP integration IDs attached to this session",
        max_length=50,
    )
    agent_preset_id: uuid.UUID | None = Field(
        default=None,
        description="Agent preset used for this session (if any)",
    )
    agent_preset_version_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Pinned preset version used for this session. "
            "If null, the session follows the preset's current version."
        ),
    )
    backend_id: str = Field(
        default="oss",
        description="Opaque agent backend identifier",
        min_length=1,
        max_length=50,
        pattern=r"^[a-z][a-z0-9_]*$",
    )
    # Omitted harnesses resolve to the selected backend's default.
    harness_type: str | None = Field(
        default=None,
        description="Execution harness; defaults to the selected backend's harness",
        min_length=1,
        max_length=50,
        pattern=r"^[a-z][a-z0-9_]*$",
    )


class AgentSessionUpdate(BaseModel):
    """Request schema for updating an agent session."""

    title: str | None = Field(
        default=None, description="Session title", min_length=1, max_length=200
    )
    tools: list[str] | None = Field(
        default=None,
        description="Extra tools added to this session alongside entity defaults",
    )
    mcp_integrations: list[str] | None = Field(
        default=None,
        description="MCP integration IDs attached to this session",
        max_length=50,
    )
    agent_preset_id: uuid.UUID | None = Field(
        default=None, description="Agent preset to use for this session"
    )
    agent_preset_version_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Pinned preset version to use for this session. "
            "Set null to follow the preset's current version."
        ),
    )
    backend_id: str | None = Field(
        default=None,
        description="Immutable agent backend identifier",
        min_length=1,
        max_length=50,
        pattern=r"^[a-z][a-z0-9_]*$",
    )
    harness_type: str | None = Field(
        default=None,
        description="Immutable execution harness",
        min_length=1,
        max_length=50,
        pattern=r"^[a-z][a-z0-9_]*$",
    )


class AgentSessionHistoryRead(BaseModel):
    """Response schema for agent session history entries."""

    id: uuid.UUID
    session_id: uuid.UUID
    content: dict[str, Any] = Field(..., description="JSONL line content")
    kind: str = Field(
        default="internal",
        description="Message kind for filtering (chat-message, internal)",
    )
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class AgentSessionCapabilities(BaseModel):
    """Optional controls the session's backend supports."""

    steering: bool = Field(
        default=False,
        description="Whether a running turn accepts steering messages",
    )
    withdrawing: bool = Field(
        default=False,
        description="Whether a running turn can take back pending user messages",
    )
    listing_pending: bool = Field(
        default=False,
        description="Whether the session can list messages the model has not read",
    )


class AgentSessionRead(BaseModel):
    """Response schema for agent session."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    # Metadata
    title: str
    created_by: uuid.UUID | None
    is_readonly: bool = Field(
        default=False,
        description="Whether the requesting actor can modify this session",
    )
    can_decide_approvals: bool = Field(
        default=True,
        description="Whether the requesting actor can approve or deny this session's tool calls",
    )
    entity_type: AgentSessionEntity
    entity_id: uuid.UUID
    channel_context: dict[str, Any] | None
    channel_linked: bool = Field(
        default=False,
        description="The session is linked to a channel thread; set by the list",
    )
    tools: list[str] | None
    mcp_integrations: list[str] | None
    agent_preset_id: uuid.UUID | None
    agent_preset_version_id: uuid.UUID | None
    agents_binding: ResolvedAgentsConfig | None = None
    backend_id: str = Field(default="oss")
    capabilities: AgentSessionCapabilities = Field(
        default_factory=AgentSessionCapabilities
    )
    # Harness
    harness_type: str | None
    # Terminal error of the most recent run, present iff it failed (errors are
    # run-ending). The detail pane reads this to show why the run failed, since
    # terminal errors are not persisted into the replayable message history.
    last_error: str | None = None
    # Stream tracking
    last_stream_id: str | None = None
    artifacts: list[Artifact] = Field(default_factory=list)
    # Session ancestry
    parent_session_id: uuid.UUID | None = None  # Legacy fork source.
    spawned_by_session_id: uuid.UUID | None = None
    forked_from_session_id: uuid.UUID | None = None
    # Timestamps
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class AgentSessionReadWithMessages(AgentSessionRead):
    """Response schema for agent session with message history."""

    # Import at runtime to avoid circular imports
    # ChatMessage is defined in chat/schemas.py
    messages: list = Field(default_factory=list, description="Session messages")


class AgentSessionReadVercel(AgentSessionRead):
    """Response schema for agent session with Vercel format messages."""

    messages: list[UIMessage] = Field(
        default_factory=list, description="Session messages in Vercel UI format"
    )


class AgentSessionArtifactsRead(BaseModel):
    """Response schema for persisted agent session artifacts."""

    artifacts: list[Artifact] = Field(default_factory=list)


class AgentPendingMessageRead(BaseModel):
    """A user message the model has not read yet."""

    id: uuid.UUID = Field(description="The ID the client sent the message under")
    type: PendingMessageType = Field(
        description=(
            "`steer` waits to join the running turn; `message` waits to start a "
            "later turn"
        )
    )
    text: str
    created_at: datetime


class AgentSessionPendingRead(BaseModel):
    """The session's user messages the model has not read, in send order."""

    session_id: uuid.UUID
    items: list[AgentPendingMessageRead]


class AgentSessionChannelSyncRead(BaseModel):
    """Whether the session's messages sync with a channel thread."""

    available: bool = Field(
        description="The session has a channel thread, or can open one when synced"
    )
    enabled: bool = Field(
        description="Messages sent in Tracecat post to the thread, and its replies"
    )
    linked: bool = Field(
        default=False, description="The session has a channel thread already"
    )
    thread: SessionChannelThread | None = Field(
        default=None,
        description="The linked thread's channel; None without a thread or channel bot reads",
    )


class AgentSessionChannelSyncUpdate(BaseModel):
    """Turn channel sync on or off; turning it on never replays earlier turns."""

    enabled: bool
    destination: ChannelDestinationRef | None = Field(
        default=None,
        description="Where to open the thread of a session that has none",
    )


class AgentSessionChannelDestinationsRead(BaseModel):
    """Where the session's thread can open: a DM, recent channels, then the rest."""

    items: list[ChannelDestination]


class AgentSessionForkRequest(BaseModel):
    """Request schema for forking an agent session."""

    entity_type: AgentSessionEntity | None = Field(
        default=None,
        description="Override entity type for the forked session. "
        "Use 'approval' for inbox forks to hide from main chat list.",
    )
    spawned_by_session_id: uuid.UUID | None = Field(
        default=None, description="Session that spawned this forked child"
    )


class AgentSessionCancelRequest(BaseModel):
    """Request schema for cancelling the active agent session turn."""

    reason: Literal["user_cancel"] = "user_cancel"


class AgentSessionCancelResponse(BaseModel):
    """Response schema for an accepted agent session cancellation request."""

    session_id: uuid.UUID
    run_id: uuid.UUID
    reason: str


class AgentBackendRead(BaseModel):
    """An enabled installed backend available for session creation."""

    id: str
    name: str


class RetitleJobRead(BaseModel):
    """Resource representation of a workspace chat retitle background job."""

    id: str | None = Field(
        default=None,
        description="Run identifier for the background retitle job, or null when idle",
    )
    status: Literal["idle", "running", "completed", "failed"] = Field(
        default="idle",
        description="Current lifecycle state of the background retitle job",
    )
    total: int = Field(
        default=0,
        description="Total broken-title sessions discovered for this run",
    )
    processed: int = Field(
        default=0,
        description="Number of sessions processed so far",
    )
    renamed: int = Field(
        default=0,
        description="Number of sessions renamed so far",
    )
    skipped: int = Field(
        default=0,
        description="Number of sessions skipped (no prompt, changed concurrently, or model returned no valid title)",
    )
    failed: int = Field(
        default=0,
        description="Number of sessions that failed to regenerate",
    )
