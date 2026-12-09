"""Chat API models for agent streaming."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from claude_agent_sdk.types import Message as ClaudeSDKMessage
from pydantic import UUID4, BaseModel, ConfigDict, Discriminator, Field, ValidationError

from tracecat.agent.adapter import vercel
from tracecat.agent.approvals.enums import ApprovalStatus
from tracecat.agent.approvals.types import PersistedApprovalDecision
from tracecat.agent.channels.messages import ChannelMessage
from tracecat.agent.common.stream_types import HarnessType
from tracecat.agent.mcp.metadata import sanitize_message_tool_inputs
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.types import ClaudeSDKMessageTA
from tracecat.chat.enums import MessageKind

if TYPE_CHECKING:
    from tracecat.db import models


class BasicChatRequest(BaseModel):
    """Simple request model for starting a chat with a text message."""

    format: Literal["basic"] = Field(default="basic", frozen=True)
    message: str = Field(
        ...,
        description="User message to send to the agent",
        min_length=1,
        max_length=10000,
    )
    model_name: str = Field(
        default="gpt-4o-mini",
        description="AI model to use",
        min_length=1,
        max_length=100,
    )
    model_provider: str = Field(
        default="openai", description="AI model provider", min_length=1, max_length=50
    )
    instructions: str | None = Field(
        default=None, description="Optional instructions for the agent", max_length=5000
    )
    context: dict[str, Any] | None = Field(
        default=None, description="Optional context data for the agent"
    )
    base_url: str | None = Field(
        default=None,
        description="Optional base URL for the model provider",
        max_length=500,
    )


class ChatPageContext(BaseModel):
    """The page a docked chat is open on.

    ``kind`` is a closed set and ``id`` is a UUID, so nothing the client sends
    here can carry free text into the prompt.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["form"] = Field(..., description="What the page shows.")
    id: uuid.UUID = Field(..., description="ID of the object the page shows.")


class VercelChatRequest(BaseModel):
    """Vercel AI SDK format request with structured UI messages."""

    kind: Literal["vercel"] = Field(default="vercel", frozen=True)
    message: vercel.UIMessage = Field(
        ..., description="User message in Vercel UI format"
    )
    model: str = Field(default="gpt-4o-mini", description="AI model to use")
    model_provider: str = Field(
        default="openai", description="AI model provider", min_length=1, max_length=50
    )
    base_url: str | None = Field(
        default=None,
        description="Optional base URL for the model provider",
        max_length=500,
    )
    page_context: ChatPageContext | None = Field(
        default=None,
        description="The page the chat is docked on. Only Workspace chat uses it.",
    )


class ChatResponse(BaseModel):
    """Response model for chat initiation."""

    stream_url: str = Field(..., description="URL to connect for SSE streaming")
    chat_id: uuid.UUID = Field(..., description="Unique chat identifier")
    active_stream_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Per-turn Redis stream ID the caller should attach to. For approval "
            "continuations, this is a newly rotated stream containing only events "
            "emitted after approval resumes. Callers must attach to this stream "
            "instead of the stream that ended at the approval pause, which may "
            "already have expired."
        ),
    )
    curr_run_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Id of the turn just spawned, used as the Temporal workflow id (not "
            "Temporal's own run_id). This bare UUID is wrapped as "
            "'agent/<curr_run_id>' when passed to Temporal as the workflow id. "
            "Returned so callers can build the stable bubble id without "
            "re-reading the session row, which terminal cleanup (finalize_turn) "
            "may have already cleared on a fast turn."
        ),
    )


class ChatCreate(BaseModel):
    """Request model for creating a new chat."""

    title: str = Field(
        ...,
        description="Human-readable title for the chat",
        min_length=1,
        max_length=200,
    )
    entity_type: AgentSessionEntity = Field(
        ..., description="Type of entity this chat is associated with"
    )
    entity_id: UUID4 = Field(..., description="ID of the associated entity")
    tools: list[str] | None = Field(
        default=None,
        description="Tools available to the agent for this chat",
    )
    agent_preset_id: uuid.UUID | None = Field(
        default=None,
        description="Agent preset used for this chat, if any",
    )
    agent_preset_version_id: uuid.UUID | None = Field(
        default=None,
        description="Pinned preset version used for this chat, if any",
    )


class ChatReadMinimal(BaseModel):
    """Model for chat metadata without messages.

    Note: Legacy Chat records are read-only (is_readonly=True).
    """

    id: UUID4 = Field(..., description="Unique chat identifier")
    title: str = Field(..., description="Human-readable title for the chat")
    user_id: UUID4 = Field(..., description="ID of the user who owns the chat")
    entity_type: AgentSessionEntity = Field(
        ..., description="Type of entity this chat is associated with"
    )
    entity_id: UUID4 = Field(..., description="ID of the associated entity")
    tools: list[str] = Field(..., description="Tools available to the agent")
    mcp_integrations: list[str] = Field(
        default_factory=list,
        description="MCP integration IDs attached to this chat",
    )
    agent_preset_id: uuid.UUID | None = Field(
        default=None,
        description="Agent preset used for this chat, if any",
    )
    agent_preset_version_id: uuid.UUID | None = Field(
        default=None,
        description="Pinned preset version used for this chat, if any",
    )
    created_at: datetime = Field(..., description="When the chat was created")
    updated_at: datetime = Field(..., description="When the chat was last updated")
    last_stream_id: str | None = Field(
        default=None,
        description="Last processed Redis stream ID for this chat",
    )
    is_readonly: bool = Field(
        default=True,
        description="Whether this chat is read-only (legacy chats cannot be modified)",
    )


class ChatRead(ChatReadMinimal):
    """Model for chat metadata with message history."""

    messages: list[ChatMessage] = Field(
        default_factory=list, description="Chat messages from Redis stream"
    )


class ChatReadVercel(ChatReadMinimal):
    """Model for chat metadata with message history in Vercel format."""

    messages: list[vercel.UIMessage] = Field(
        default_factory=list, description="Chat messages from Redis stream"
    )


class ChatUpdate(BaseModel):
    """Request model for updating chat properties."""

    tools: list[str] | None = Field(
        default=None, description="Tools available to the agent"
    )
    title: str | None = Field(
        default=None, description="Chat title", min_length=1, max_length=200
    )
    agent_preset_id: uuid.UUID | None = Field(
        default=None,
        description="Agent preset to use for the chat session (set to null for default instructions)",
    )
    agent_preset_version_id: uuid.UUID | None = Field(
        default=None,
        description="Pinned preset version to use for the chat session",
    )


class ApprovalRead(BaseModel):
    """Response schema for approval data in chat timeline."""

    id: uuid.UUID
    tool_call_id: str
    tool_name: str
    tool_call_args: dict[str, Any] | None = None
    status: ApprovalStatus
    reason: str | None = None
    decision: PersistedApprovalDecision | None = None
    approved_by: uuid.UUID | None = None
    approved_at: datetime | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class MessageAuthor(BaseModel):
    """The Tracecat user who sent a message."""

    id: uuid.UUID
    email: str
    first_name: str | None = None
    last_name: str | None = None

    model_config = {"from_attributes": True}


class PeerMessagePayload(BaseModel):
    """Display-only payload for an agent-to-agent peer message."""

    from_peer: str = Field(..., description="Sender peer name (or 'root')")
    session_id: str | None = Field(
        default=None, description="Sender session UUID, when known"
    )
    hop: int | None = Field(default=None, description="Hop count in the active turn")
    text: str = Field(..., description="Display text of the peer message")


class PeerNoticePayload(BaseModel):
    """Display-only payload for an agent peer completion notice."""

    peer: str = Field(..., description="Name of the peer that settled")
    session_id: str | None = Field(
        default=None, description="Peer session UUID, when known"
    )
    status: str = Field(
        default="unknown",
        description="Settlement status (completed, failed, max_turns, overflow, cancelled)",
    )
    submission_id: int | None = Field(
        default=None, description="Settled submission id in the peer conversation"
    )
    chars: int | None = Field(
        default=None, description="Character count of the peer output"
    )
    excerpt: str | None = Field(
        default=None, description="Short excerpt of completed peer output"
    )
    reason: str | None = Field(
        default=None, description="Failure or cancellation reason, when not completed"
    )


class ChatMessage(BaseModel):
    """Model for a chat message with typed message payload.

    This model supports multiple message kinds:
    - kind=CHAT_MESSAGE: Contains message field with user/assistant content
    - kind=APPROVAL_REQUEST/APPROVAL_DECISION: Contains approval field with approval data
    - kind=COMPACTION: Contains compaction field with compaction status data
    - kind=CANCELLED: Contains cancelled field with turn-cancelled marker data
    - kind=PEER_MESSAGE: Contains peer_message field with agent-to-agent message data
    - kind=PEER_NOTICE: Contains peer_notice field with peer completion notice data
    """

    id: str = Field(..., description="Unique message identifier")
    kind: MessageKind = Field(
        default=MessageKind.CHAT_MESSAGE,
        description="Message kind for rendering",
    )
    message: ClaudeSDKMessage | None = Field(
        default=None,
        description="The deserialized message (for kind=CHAT_MESSAGE)",
    )
    approval: ApprovalRead | None = Field(
        default=None,
        description="Approval data for approval bubble rendering (for kind=APPROVAL_REQUEST/APPROVAL_DECISION)",
    )
    compaction: dict[str, Any] | None = Field(
        default=None,
        description="Compaction status data for badge rendering (for kind=COMPACTION)",
    )
    cancelled: dict[str, Any] | None = Field(
        default=None,
        description="Turn-cancelled marker data (for kind=CANCELLED)",
    )
    peer_message: PeerMessagePayload | None = Field(
        default=None,
        description="Agent-to-agent peer message payload (for kind=PEER_MESSAGE)",
    )
    peer_notice: PeerNoticePayload | None = Field(
        default=None,
        description="Agent peer completion notice payload (for kind=PEER_NOTICE)",
    )
    created_at: datetime | None = Field(
        default=None,
        description="When the agent runtime recorded the message",
    )
    channel_message: ChannelMessage | None = Field(
        default=None,
        description="The channel message a user message's text renders, decoded",
    )
    author: MessageAuthor | None = Field(
        default=None,
        description="The Tracecat user who sent a user message, when recorded",
    )

    @classmethod
    def from_db(cls, db_msg: models.ChatMessage) -> ChatMessage | None:
        """Deserialize a supported database message."""
        sanitized_data = sanitize_message_tool_inputs(db_msg.data)
        try:
            message = ClaudeSDKMessageTA.validate_python(sanitized_data)
        except ValidationError:
            # Legacy harness rows are unsupported; a bad Claude row is corruption.
            if db_msg.harness == HarnessType.CLAUDE_CODE.value:
                raise
            return None
        return cls(id=str(db_msg.id), message=message)


# --- Approvals (CE Handshake) -------------------------------------------------


class ApprovalItem(BaseModel):
    """Single pending approval request for a tool call."""

    tool_call_id: str = Field(..., description="The unique tool call ID")
    tool_name: str = Field(..., description="Fully-qualified tool name")
    args: dict[str, Any] | str | None = Field(
        default=None, description="Original args proposed by the model"
    )


class AwaitingApproval(BaseModel):
    """Normalized API envelope when a run is awaiting approvals."""

    status: Literal["awaiting_approval"] = Field(default="awaiting_approval")
    session_id: uuid.UUID
    items: list[ApprovalItem]


class ApprovalDecision(BaseModel):
    """Operator decision for a pending approval."""

    tool_call_id: str
    action: Literal["approve", "override", "deny"]
    override_args: dict[str, Any] | None = None
    reason: str | None = None
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Optional metadata captured with the decision (e.g. external actor identity).",
    )


class ContinueRunRequest(BaseModel):
    """Payload to continue a CE run after collecting approvals."""

    kind: Literal["continue"] = Field(default="continue", frozen=True)
    decisions: list[ApprovalDecision]
    source: Literal["inbox", "slack"] = Field(
        default="inbox",
        description=(
            "Origin of the approval decision submission. "
            "Use 'inbox' for Tracecat UI/API and 'slack' for Slack actions."
        ),
    )


# Union type for chat requests - supports both simple and Vercel formats
ChatRequest = Annotated[VercelChatRequest | ContinueRunRequest, Discriminator("kind")]
