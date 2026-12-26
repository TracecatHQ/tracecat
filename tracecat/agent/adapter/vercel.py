"""Data models and adapter logic for the Vercel AI SDK.

Spec: https://sdk.vercel.ai/docs/concepts/stream-protocol#data-stream-protocol
Data models: https://github.com/vercel/ai/blob/b024298c/packages/ai/src/ui/ui-messages.ts
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Iterator
from datetime import datetime
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    NotRequired,
    TypedDict,
    TypeGuard,
    cast,
)

import pydantic
from claude_agent_sdk.types import (
    AssistantMessage,
    TextBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import (
    Message as ClaudeSDKMessage,
)
from pydantic_core import to_json

from tracecat.agent.approvals.enums import ApprovalStatus
from tracecat.agent.channels.messages import ChannelMessage
from tracecat.agent.common.stream_types import (
    StreamEventType,
    ToolCallContent,
    UnifiedStreamEvent,
    parse_vercel_frame_cursor,
)
from tracecat.agent.common.tool_inputs import (
    AGENT_TOOL_NAMES,
    sanitize_agent_tool_input,
)
from tracecat.agent.mcp.metadata import strip_proxy_tool_metadata
from tracecat.agent.mcp.utils import normalize_mcp_tool_name
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.stream.events import (
    StreamDelta,
    StreamEnd,
    StreamError,
    StreamEvent,
    StreamKeepAlive,
    StreamSessionEvent,
)
from tracecat.artifacts.schemas import ARTIFACT_DATA_PART_TYPE
from tracecat.chat.constants import (
    AGENT_CHUNK_DATA_PART_TYPE,
    APPROVAL_DATA_PART_TYPE,
    APPROVAL_REQUEST_HEADER,
    CANCELLED_DATA_PART_TYPE,
    CHANNEL_MESSAGE_DATA_PART_TYPE,
    COMPACTION_DATA_PART_TYPE,
    PEER_MESSAGE_DATA_PART_TYPE,
    PEER_NOTICE_DATA_PART_TYPE,
    USER_MESSAGE_DATA_PART_TYPE,
)
from tracecat.chat.enums import MessageKind
from tracecat.logger import logger

if TYPE_CHECKING:
    from tracecat.chat.schemas import ChatMessage
# Using a type alias for ProviderMetadata since its structure is not defined.
ProviderMetadata = dict[str, dict[str, Any]]


def _approval_item_to_data_part(item: ToolCallContent) -> dict[str, Any]:
    """Convert a stream approval item into the UI approval-card payload."""
    data: dict[str, Any] = {
        "tool_call_id": item.id,
        "tool_name": item.name,
        "args": strip_proxy_tool_metadata(item.input),
    }
    if item.status is not None:
        data["status"] = item.status
    if item.decision is not None:
        data["decision"] = item.decision
    if item.reason is not None:
        data["reason"] = item.reason
    return data


def _extract_structured_error(output: Any) -> str | None:
    """Extract error message from structured error format.

    The MCP proxy server returns errors as JSON: {"success": false, "error": "..."}
    This is a workaround for Claude Agent SDK not propagating is_error flag.

    The output can come in several formats:
    1. Direct string: '{"success": false, "error": "..."}'
    2. MCP content array: [{"type": "text", "text": '{"success": false, ...}'}]
    3. Already parsed dict with success/error keys

    Args:
        output: Tool output which may contain structured error in various formats.

    Returns:
        Error message if structured error detected, None otherwise.
    """
    text_to_parse: str | None = None

    # Handle MCP content array format: [{"type": "text", "text": "..."}]
    if isinstance(output, list) and len(output) > 0:
        first_item = output[0]
        if isinstance(first_item, dict) and first_item.get("type") == "text":
            text_to_parse = first_item.get("text")

    # Handle direct string
    elif isinstance(output, str):
        text_to_parse = output

    # Handle already-parsed dict
    elif isinstance(output, dict):
        if output.get("success") is False and isinstance(output.get("error"), str):
            return output["error"]
        return None

    if not text_to_parse:
        return None

    try:
        parsed = json.loads(text_to_parse)
        if (
            isinstance(parsed, dict)
            and parsed.get("success") is False
            and isinstance(parsed.get("error"), str)
        ):
            return parsed["error"]
    except (json.JSONDecodeError, TypeError):
        pass
    return None


# ==============================================================================
# 1. Models for UI Parts with Fixed 'type' Literals
# ==============================================================================


class TextUIPart(TypedDict):
    """A text part of a message."""

    type: Literal["text"]
    text: str
    state: NotRequired[Literal["streaming", "done"]]
    providerMetadata: NotRequired[ProviderMetadata]


class ReasoningUIPart(TypedDict):
    """A reasoning part of a message."""

    type: Literal["reasoning"]
    text: str
    state: NotRequired[Literal["streaming", "done"]]
    providerMetadata: NotRequired[ProviderMetadata]


class SourceUrlUIPart(TypedDict):
    """A source URL part of a message."""

    type: Literal["source-url"]
    sourceId: str
    url: str
    title: NotRequired[str]
    providerMetadata: NotRequired[ProviderMetadata]


class SourceDocumentUIPart(TypedDict):
    """A document source part of a message."""

    type: Literal["source-document"]
    sourceId: str
    mediaType: str
    title: str
    filename: NotRequired[str]
    providerMetadata: NotRequired[ProviderMetadata]


class FileUIPart(TypedDict):
    """A file part of a message."""

    type: Literal["file"]
    mediaType: str
    url: str
    filename: NotRequired[str]
    providerMetadata: NotRequired[ProviderMetadata]


class StepStartUIPart(TypedDict):
    """A step boundary part of a message."""

    type: Literal["step-start"]


# ==============================================================================
# 2. Models for Complex Nested Parts (Tools)
# ==============================================================================

# -------------------------- DynamicToolUIPart ---------------------------------
# This part has a fixed 'type' but is internally a discriminated union on 'state'.


class DynamicToolUIPartInputStreaming(TypedDict):
    type: Literal["dynamic-tool"]
    toolName: str
    toolCallId: str
    state: Literal["input-streaming"]
    input: NotRequired[Any]
    output: NotRequired[None]
    errorText: NotRequired[None]


class DynamicToolUIPartInputAvailable(TypedDict):
    type: Literal["dynamic-tool"]
    toolName: str
    toolCallId: str
    state: Literal["input-available"]
    input: Any
    output: NotRequired[None]
    errorText: NotRequired[None]
    callProviderMetadata: NotRequired[ProviderMetadata]


class DynamicToolUIPartOutputAvailable(TypedDict):
    type: Literal["dynamic-tool"]
    toolName: str
    toolCallId: str
    state: Literal["output-available"]
    input: Any
    output: Any
    errorText: NotRequired[None]
    callProviderMetadata: NotRequired[ProviderMetadata]
    preliminary: NotRequired[bool]


class DynamicToolUIPartOutputError(TypedDict):
    type: Literal["dynamic-tool"]
    toolName: str
    toolCallId: str
    state: Literal["output-error"]
    input: Any
    output: NotRequired[None]
    errorText: str
    callProviderMetadata: NotRequired[ProviderMetadata]


# A union of all possible states for a DynamicToolUIPart.
# The individual models will be used in the final UIMessagePart union.
DynamicToolUIPart = (
    DynamicToolUIPartInputStreaming
    | DynamicToolUIPartInputAvailable
    | DynamicToolUIPartOutputAvailable
    | DynamicToolUIPartOutputError
)

# ==============================================================================
# 3. Models for UI Parts with Dynamic 'type' (using regex patterns)
# ==============================================================================


# ----------------------------- DataUIPart -------------------------------------
class DataUIPart(TypedDict):
    """A custom data part, where type matches 'data-...'."""

    type: Annotated[str, pydantic.Field(pattern=r"^data-.+$")]
    id: NotRequired[str]
    data: Any


# ----------------------------- ToolUIPart -------------------------------------
# This part has a dynamic 'type' ('tool-...') and is also a discriminated
# union on 'state'.


class ToolUIPartInputStreaming(TypedDict):
    type: str
    toolCallId: str
    state: Literal["input-streaming"]
    input: NotRequired[Any]
    providerExecuted: NotRequired[bool]
    output: NotRequired[None]
    errorText: NotRequired[None]


class ToolUIPartInputAvailable(TypedDict):
    type: str
    toolCallId: str
    state: Literal["input-available"]
    input: Any
    providerExecuted: NotRequired[bool]
    output: NotRequired[None]
    errorText: NotRequired[None]
    callProviderMetadata: NotRequired[ProviderMetadata]


class ToolUIPartOutputAvailable(TypedDict):
    type: str
    toolCallId: str
    state: Literal["output-available"]
    input: Any
    output: Any
    errorText: NotRequired[None]
    providerExecuted: NotRequired[bool]
    callProviderMetadata: NotRequired[ProviderMetadata]
    preliminary: NotRequired[bool]


class ToolUIPartOutputError(TypedDict):
    type: str
    toolCallId: str
    state: Literal["output-error"]
    input: NotRequired[Any]
    rawInput: NotRequired[Any]
    output: NotRequired[None]
    errorText: str
    providerExecuted: NotRequired[bool]
    callProviderMetadata: NotRequired[ProviderMetadata]


# Union for the generic ToolUIPart, discriminated by 'state'.
ToolUIPart = (
    ToolUIPartInputStreaming
    | ToolUIPartInputAvailable
    | ToolUIPartOutputAvailable
    | ToolUIPartOutputError
)

# ==============================================================================
# 4. Final Union of All Message Part Models
# ==============================================================================

# The final UIMessagePart is a Union without nested discriminators.
# We list all variants explicitly to avoid OpenAPI schema generation issues
# with nested discriminated unions.
UIMessagePart = (
    TextUIPart
    | ReasoningUIPart
    | SourceUrlUIPart
    | SourceDocumentUIPart
    | FileUIPart
    | StepStartUIPart
    | DynamicToolUIPartInputStreaming
    | DynamicToolUIPartInputAvailable
    | DynamicToolUIPartOutputAvailable
    | DynamicToolUIPartOutputError
    | ToolUIPart
    | DataUIPart
)


# ==============================================================================
# Type Guards for UI Parts
# ==============================================================================


def is_text_ui_part(part: UIMessagePart) -> TypeGuard[TextUIPart]:
    return isinstance(part, dict) and part.get("type") == "text"


def is_reasoning_ui_part(part: UIMessagePart) -> TypeGuard[ReasoningUIPart]:
    return isinstance(part, dict) and part.get("type") == "reasoning"


def is_file_ui_part(part: UIMessagePart) -> TypeGuard[FileUIPart]:
    return isinstance(part, dict) and part.get("type") == "file"


def is_dynamic_tool_part(
    part: UIMessagePart | DynamicToolUIPart,
) -> TypeGuard[DynamicToolUIPart]:
    return isinstance(part, dict) and part.get("type") == "dynamic-tool"


def is_tool_part(part: UIMessagePart | ToolUIPart) -> TypeGuard[ToolUIPart]:
    return (
        isinstance(part, dict)
        and isinstance(part.get("type"), str)
        and part["type"].startswith("tool-")
    )


# ==============================================================================
# 5. Top-Level UIMessage Model
# ==============================================================================


class UIMessage(pydantic.BaseModel):
    """
    Pydantic model for AI SDK UI Messages, used for validation between
    frontend and backend.
    """

    id: str
    role: Literal["system", "user", "assistant"]
    metadata: Any | None = None
    parts: list[UIMessagePart]
    model_config = pydantic.ConfigDict(extra="forbid")


# ==============================================================================
# 6. Top-Level Request Body Model for FastAPI
# ==============================================================================


class VercelAIRequest(pydantic.BaseModel):
    """
    Represents the entire JSON body sent from the Vercel AI SDK frontend.
    """

    messages: list[UIMessage]
    model: str | None = None
    webSearch: bool | None = None
    trigger: str | None = None
    id: str | None = None  # The top-level ID seems to be the chat ID

    # Allow other fields that might be sent by the client
    model_config = pydantic.ConfigDict(extra="allow")


# ==============================================================================
# 7. Conversion Logic and Helper Functions
# ==============================================================================

# ==============================================================================
# 8. Vercel AI SDK Data Stream Protocol Adapter
# ==============================================================================


@dataclasses.dataclass(slots=True, kw_only=True)
class StartEventPayload:
    type: Literal["start"] = dataclasses.field(init=False, default="start")
    messageId: str


@dataclasses.dataclass(slots=True, kw_only=True)
class FinishEventPayload:
    type: Literal["finish"] = dataclasses.field(init=False, default="finish")


@dataclasses.dataclass(slots=True, kw_only=True)
class TextStartEventPayload:
    type: Literal["text-start"] = dataclasses.field(init=False, default="text-start")
    id: str


@dataclasses.dataclass(slots=True, kw_only=True)
class TextDeltaEventPayload:
    type: Literal["text-delta"] = dataclasses.field(init=False, default="text-delta")
    id: str
    delta: str


@dataclasses.dataclass(slots=True, kw_only=True)
class TextEndEventPayload:
    type: Literal["text-end"] = dataclasses.field(init=False, default="text-end")
    id: str


@dataclasses.dataclass(slots=True, kw_only=True)
class ReasoningStartEventPayload:
    type: Literal["reasoning-start"] = dataclasses.field(
        init=False, default="reasoning-start"
    )
    id: str


@dataclasses.dataclass(slots=True, kw_only=True)
class ReasoningDeltaEventPayload:
    type: Literal["reasoning-delta"] = dataclasses.field(
        init=False, default="reasoning-delta"
    )
    id: str
    delta: str


@dataclasses.dataclass(slots=True, kw_only=True)
class ReasoningEndEventPayload:
    type: Literal["reasoning-end"] = dataclasses.field(
        init=False, default="reasoning-end"
    )
    id: str


@dataclasses.dataclass(slots=True, kw_only=True)
class ToolInputStartEventPayload:
    type: Literal["tool-input-start"] = dataclasses.field(
        init=False, default="tool-input-start"
    )
    toolCallId: str
    toolName: str


@dataclasses.dataclass(slots=True, kw_only=True)
class ToolInputDeltaEventPayload:
    type: Literal["tool-input-delta"] = dataclasses.field(
        init=False, default="tool-input-delta"
    )
    toolCallId: str
    inputTextDelta: str


@dataclasses.dataclass(slots=True, kw_only=True)
class ToolInputAvailableEventPayload:
    type: Literal["tool-input-available"] = dataclasses.field(
        init=False, default="tool-input-available"
    )
    toolCallId: str
    toolName: str
    input: Any

    def __post_init__(self) -> None:
        if isinstance(self.input, dict):
            self.input = strip_proxy_tool_metadata(self.input)


@dataclasses.dataclass(slots=True, kw_only=True)
class ToolOutputAvailableEventPayload:
    type: Literal["tool-output-available"] = dataclasses.field(
        init=False, default="tool-output-available"
    )
    toolCallId: str
    output: Any


@dataclasses.dataclass(slots=True, kw_only=True)
class PreliminaryToolOutputAvailableEventPayload:
    """Progress output for a tool call that a later final output replaces."""

    type: Literal["tool-output-available"] = dataclasses.field(
        init=False, default="tool-output-available"
    )
    toolCallId: str
    output: Any
    preliminary: Literal[True] = dataclasses.field(init=False, default=True)


@dataclasses.dataclass(slots=True, kw_only=True)
class CompactionDataPayload:
    phase: Literal["started", "completed", "failed"]
    pre_tokens: int | None = None


@dataclasses.dataclass(slots=True, kw_only=True)
class DataEventPayload:
    type: str
    data: Any

    def __post_init__(self) -> None:
        if not self.type.startswith("data-"):
            msg = "Data event types must start with 'data-'"
            raise ValueError(msg)


@dataclasses.dataclass(slots=True, kw_only=True)
class ErrorEventPayload:
    type: Literal["error"] = dataclasses.field(init=False, default="error")
    errorText: str


@dataclasses.dataclass(slots=True, kw_only=True)
class AgentChunkData:
    """One child-session UI chunk, addressed for client-side routing."""

    session_id: str
    event_id: str
    index: int
    """Position of ``chunk`` among the chunks produced for ``event_id``.

    ``(event_id, index)`` is the client dedupe key; stream reconnects replay the
    turn from the start and reproduce the same keys.
    """
    chunk: VercelSSEPayload


@dataclasses.dataclass(slots=True, kw_only=True)
class PeerAgentChunkData(AgentChunkData):
    """One persistent-peer UI chunk carrying the peer's unique name."""

    peer: str


@dataclasses.dataclass(slots=True, kw_only=True)
class TimedPeerAgentChunkData(PeerAgentChunkData):
    """Persistent-peer UI chunk carrying the Redis stream entry timestamp (epoch ms)."""

    stream_time_ms: int


@dataclasses.dataclass(slots=True, kw_only=True)
class AgentChunkEventPayload:
    """Transient data part wrapping a child session's UI chunk."""

    type: str = dataclasses.field(init=False, default=AGENT_CHUNK_DATA_PART_TYPE)
    transient: Literal[True] = dataclasses.field(init=False, default=True)
    data: AgentChunkData | PeerAgentChunkData


VercelSSEPayload = (
    StartEventPayload
    | FinishEventPayload
    | TextStartEventPayload
    | TextDeltaEventPayload
    | TextEndEventPayload
    | ReasoningStartEventPayload
    | ReasoningDeltaEventPayload
    | ReasoningEndEventPayload
    | ToolInputStartEventPayload
    | ToolInputDeltaEventPayload
    | ToolInputAvailableEventPayload
    | ToolOutputAvailableEventPayload
    | PreliminaryToolOutputAvailableEventPayload
    | DataEventPayload
    | ErrorEventPayload
    | AgentChunkEventPayload
)


def format_sse(data: VercelSSEPayload, sse_id: str | None = None) -> str:
    """Formats a payload into a Server-Sent Event string.

    When ``sse_id`` is given, emit an ``id:`` line so the browser records it as
    the Last-Event-ID for reconnect.
    """
    prefix = f"id: {sse_id}\n" if sse_id else ""
    return f"{prefix}data: {to_json(data).decode()}\n\n"


@dataclasses.dataclass
class _PartState:
    part_id: str
    part_type: Literal["text", "reasoning", "tool"]
    tool_call: ToolCallContent | None = None
    open: bool = True


@dataclasses.dataclass
class VercelStreamContext:
    """State machine that converts unified agent events into AI SDK SSE frames.

    The context keeps a part registry keyed by the provider's part index so that
    text, reasoning, and tool blocks can stream concurrently without stepping on
    each other's identifiers. Each entry records the synthetic Vercel message ID,
    the part kind, and any active tool invocation metadata so we can emit
    consistent start/delta/end sequences required by the Vercel protocol.
    """

    message_id: str | None
    # Active parts keyed by event index -> maintains per-part lifecycle state.
    part_states: dict[int, _PartState] = dataclasses.field(default_factory=dict)
    tool_finished: dict[str, bool] = dataclasses.field(default_factory=dict)
    tool_input_emitted: dict[str, bool] = dataclasses.field(default_factory=dict)
    tool_index: dict[str, int] = dataclasses.field(default_factory=dict)
    pending_data_events: list[DataEventPayload] = dataclasses.field(
        default_factory=list
    )
    # Cache approval data for continuation reconstruction
    approval_tool_name: dict[str, str] = dataclasses.field(default_factory=dict)
    approval_input: dict[str, Any] = dataclasses.field(default_factory=dict)
    # Count of repair frames synthesized on resume (a *_DELTA reopening a part
    # whose start was emitted before the reconnect cursor). These frames did not
    # exist in the original stream, so sse_vercel must emit them but neither count
    # them toward the composite frame index nor apply the resume-drop filter.
    repair_frames: int = 0
    # Stable seed for part ids created while converting the current event. Child
    # session contexts set it to the runtime's event id so a replay from the
    # start recreates the same part ids, keeping client-side chunk dedupe valid.
    # Root contexts leave it unset and use random ids.
    part_id_seed: str | None = None

    def _create_part_state(
        self,
        index: int,
        part_type: Literal["text", "reasoning", "tool"],
        tool_call: ToolCallContent | None = None,
    ) -> _PartState:
        """Register a fresh part and return its tracking record."""
        if self.part_id_seed is None:
            part_id = f"msg_{uuid.uuid4().hex}"
        else:
            part_id = f"msg_{self.part_id_seed}:{index}"
        state = _PartState(part_id=part_id, part_type=part_type, tool_call=tool_call)
        self.part_states[index] = state
        if tool_call is not None:
            self.tool_index[tool_call.id] = index
        return state

    def enqueue_data_event(self, payload: DataEventPayload) -> None:
        """Stage a data payload (e.g. approvals) to stream before tool parts."""
        self.pending_data_events.append(payload)

    def flush_data_events(self) -> list[DataEventPayload]:
        """Return and clear any staged data payloads."""
        if not self.pending_data_events:
            return []
        events = self.pending_data_events.copy()
        self.pending_data_events.clear()
        return events

    def _finalize_part(self, index: int) -> list[VercelSSEPayload]:
        """Close a part and emit any ending SSE frames that are still pending."""
        state = self.part_states.pop(index, None)
        if state is None or not state.open:
            return []

        events: list[VercelSSEPayload] = []
        if state.part_type == "text":
            events.append(TextEndEventPayload(id=state.part_id))
        elif state.part_type == "reasoning":
            events.append(ReasoningEndEventPayload(id=state.part_id))
        elif state.part_type == "tool" and state.tool_call is not None:
            tool_call_id = state.tool_call.id
            if not self.tool_input_emitted.get(tool_call_id, False):
                events.append(
                    ToolInputAvailableEventPayload(
                        toolCallId=tool_call_id,
                        toolName=state.tool_call.name,
                        input=state.tool_call.input,
                    )
                )
                self.tool_input_emitted[tool_call_id] = True
            self.tool_index.pop(tool_call_id, None)

        state.open = False
        return events

    def collect_current_part_end_events(
        self, index: int | None = None
    ) -> list[VercelSSEPayload]:
        """Generate SSE frames required to close active parts."""
        if index is not None:
            return self._finalize_part(index)

        events: list[VercelSSEPayload] = []
        for part_index in list(self.part_states.keys()):
            events.extend(self._finalize_part(part_index))
        return events

    async def handle_event(
        self, event: UnifiedStreamEvent
    ) -> AsyncIterator[VercelSSEPayload]:
        for data_event in self.flush_data_events():
            yield data_event
        async for payload in self._handle_unified_event(event):
            yield payload

    async def _handle_unified_event(
        self, event: UnifiedStreamEvent
    ) -> AsyncIterator[VercelSSEPayload]:
        """Processes a unified stream event and yields Vercel SDK SSE events."""
        match event.type:
            case StreamEventType.TEXT_START:
                # Close any existing stream for this index
                if event.part_id is not None:
                    for message in self.collect_current_part_end_events(
                        index=event.part_id
                    ):
                        yield message
                state = self._create_part_state(event.part_id or 0, "text")
                yield TextStartEventPayload(id=state.part_id)
                if event.text:
                    yield TextDeltaEventPayload(id=state.part_id, delta=event.text)

            case StreamEventType.TEXT_DELTA:
                if event.part_id is not None:
                    state = self.part_states.get(event.part_id)
                    if state is None:
                        # Resume landed mid-text-block: the TEXT_START was emitted
                        # before the reconnect cursor, so this fresh context never
                        # opened the part. Lazily open one so the tail renders as a
                        # new text part in the same bubble instead of vanishing.
                        # This start is a repair frame (not in the original stream).
                        state = self._create_part_state(event.part_id, "text")
                        self.repair_frames += 1
                        yield TextStartEventPayload(id=state.part_id)
                    if event.text:
                        yield TextDeltaEventPayload(id=state.part_id, delta=event.text)

            case StreamEventType.TEXT_STOP:
                if event.part_id is not None:
                    for message in self._finalize_part(event.part_id):
                        yield message

            case StreamEventType.THINKING_START:
                if event.part_id is not None:
                    for message in self.collect_current_part_end_events(
                        index=event.part_id
                    ):
                        yield message
                state = self._create_part_state(event.part_id or 0, "reasoning")
                yield ReasoningStartEventPayload(id=state.part_id)
                if event.thinking:
                    yield ReasoningDeltaEventPayload(
                        id=state.part_id, delta=event.thinking
                    )

            case StreamEventType.THINKING_DELTA:
                if event.part_id is not None:
                    state = self.part_states.get(event.part_id)
                    if state is None:
                        # Resume landed mid-thinking-block (see TEXT_DELTA above):
                        # lazily open a reasoning part so the tail isn't dropped.
                        # This start is a repair frame (not in the original stream).
                        state = self._create_part_state(event.part_id, "reasoning")
                        self.repair_frames += 1
                        yield ReasoningStartEventPayload(id=state.part_id)
                    if event.thinking:
                        yield ReasoningDeltaEventPayload(
                            id=state.part_id, delta=event.thinking
                        )

            case StreamEventType.THINKING_STOP:
                if event.part_id is not None:
                    for message in self._finalize_part(event.part_id):
                        yield message

            case StreamEventType.TOOL_CALL_START:
                if event.part_id is not None:
                    for message in self.collect_current_part_end_events(
                        index=event.part_id
                    ):
                        yield message
                tool_call_id = event.tool_call_id or str(uuid.uuid4())
                tool_name = event.tool_name or "unknown"
                tool_call = ToolCallContent(
                    id=tool_call_id,
                    name=tool_name,
                    input=strip_proxy_tool_metadata(event.tool_input or {}),
                )
                state = self._create_part_state(
                    event.part_id or 0, "tool", tool_call=tool_call
                )
                self.tool_finished.pop(tool_call_id, None)
                self.tool_input_emitted[tool_call_id] = False
                yield ToolInputStartEventPayload(
                    toolCallId=tool_call_id, toolName=tool_name
                )

            case StreamEventType.TOOL_CALL_DELTA:
                if event.part_id is not None:
                    state = self.part_states.get(event.part_id)
                    if state and state.tool_call and event.text:
                        if state.tool_call.name not in AGENT_TOOL_NAMES:
                            yield ToolInputDeltaEventPayload(
                                toolCallId=state.tool_call.id,
                                inputTextDelta=event.text,
                            )

            case StreamEventType.TOOL_CALL_STOP:
                if event.part_id is not None:
                    state = self.part_states.get(event.part_id)
                    if state and state.tool_call:
                        tool_call_id = state.tool_call.id
                        if not self.tool_input_emitted.get(tool_call_id, False):
                            # Emit final tool input
                            tool_name = event.tool_name or state.tool_call.name
                            tool_input = sanitize_agent_tool_input(
                                tool_name,
                                event.tool_input or state.tool_call.input,
                            )
                            yield ToolInputAvailableEventPayload(
                                toolCallId=tool_call_id,
                                toolName=tool_name,
                                input=tool_input,
                            )
                            self.tool_input_emitted[tool_call_id] = True
                    for message in self._finalize_part(event.part_id):
                        yield message

            case StreamEventType.TOOL_RESULT:
                tool_call_id = event.tool_call_id or "unknown"
                has_known_tool_input = self.tool_input_emitted.get(tool_call_id, False)
                has_cached_tool_metadata = tool_call_id in self.approval_tool_name

                # Close any open part for this tool
                if tool_call_id in self.tool_index:
                    index = self.tool_index[tool_call_id]
                    for message in self.collect_current_part_end_events(index=index):
                        yield message
                    has_known_tool_input = True

                if (
                    not has_known_tool_input
                    and not has_cached_tool_metadata
                    and event.tool_name is None
                ):
                    logger.debug(
                        "Skipping uncorrelated tool result without tool metadata",
                        tool_call_id=tool_call_id,
                    )
                    return

                # Ensure input-available before output
                if not self.tool_input_emitted.get(tool_call_id, False):
                    tool_name = (
                        self.approval_tool_name.get(tool_call_id)
                        or event.tool_name
                        or "tool"
                    )
                    yield ToolInputAvailableEventPayload(
                        toolCallId=tool_call_id,
                        toolName=tool_name,
                        input=self.approval_input.get(tool_call_id, {}),
                    )
                    self.tool_input_emitted[tool_call_id] = True

                if event.preliminary:
                    # Progress output: keep the call correlated so the final
                    # result still maps onto the same tool part without
                    # re-emitting its input.
                    yield PreliminaryToolOutputAvailableEventPayload(
                        toolCallId=tool_call_id,
                        output=event.tool_output,
                    )
                    return

                self.tool_finished[tool_call_id] = True
                self.tool_input_emitted.pop(tool_call_id, None)

                # Check for structured error format from MCP proxy
                # (workaround for Claude Agent SDK not propagating is_error)
                structured_error = _extract_structured_error(event.tool_output)

                if event.is_error or structured_error:
                    error_text = (
                        structured_error
                        or event.tool_output
                        or event.error
                        or "Unknown error"
                    )
                    yield ToolOutputAvailableEventPayload(
                        toolCallId=tool_call_id,
                        output={"errorText": error_text},
                    )
                else:
                    yield ToolOutputAvailableEventPayload(
                        toolCallId=tool_call_id,
                        output=event.tool_output,
                    )

            case StreamEventType.COMPACTION:
                metadata = event.metadata or {}
                payload = CompactionDataPayload(
                    phase=metadata["phase"],
                    pre_tokens=metadata.get("pre_tokens"),
                )
                yield DataEventPayload(
                    type=COMPACTION_DATA_PART_TYPE,
                    data=payload,
                )

            case StreamEventType.ARTIFACT:
                if event.artifact_data is None:
                    logger.warning("Skipping malformed artifact stream event")
                    return
                yield DataEventPayload(
                    type=ARTIFACT_DATA_PART_TYPE,
                    data=event.artifact_data.to_dict(),
                )

            case StreamEventType.CANCELLED:
                metadata = event.metadata or {}
                reason = metadata.get("reason")
                raw_tool_call_ids = metadata.get("tool_call_ids")
                tool_call_ids = [
                    item
                    for item in (
                        raw_tool_call_ids if isinstance(raw_tool_call_ids, list) else []
                    )
                    if isinstance(item, str)
                ]
                yield DataEventPayload(
                    type=CANCELLED_DATA_PART_TYPE,
                    data={
                        "reason": reason if isinstance(reason, str) else None,
                        # Structured interrupt metadata: the tool calls this
                        # interrupt aborted, so the UI can render them as
                        # "interrupted" without inspecting error text.
                        "tool_call_ids": tool_call_ids,
                    },
                )

            case StreamEventType.USER_MESSAGE:
                message_id = (event.metadata or {}).get("id")
                data: dict[str, Any] = {
                    "id": message_id if isinstance(message_id, str) else None,
                    "text": event.text or "",
                }
                # Same shape as a history message's `metadata.author`.
                if isinstance(author := (event.metadata or {}).get("author"), dict):
                    data["author"] = author
                origin = (event.metadata or {}).get("origin")
                if origin == UserMessageOrigin.CHANNEL and (
                    channel_message := ChannelMessage.parse(data["text"])
                ):
                    data["text"] = channel_message.text
                    data["channel_message"] = channel_message.model_dump(mode="json")
                yield DataEventPayload(type=USER_MESSAGE_DATA_PART_TYPE, data=data)

            case StreamEventType.ERROR:
                yield ErrorEventPayload(errorText=event.error or "Unknown error")

            case StreamEventType.APPROVAL_REQUEST:
                # Unified approval request from the durable runtime.
                if event.approval_items:
                    for item in event.approval_items:
                        sanitized_input = strip_proxy_tool_metadata(item.input)
                        # Cache tool data for UI reconstruction on continuation
                        self.approval_tool_name[item.id] = item.name
                        self.approval_input[item.id] = sanitized_input

                        # Finalize any open tool parts so UI shows input-available
                        if item.id in self.tool_index:
                            index = self.tool_index[item.id]
                            for end_evt in self.collect_current_part_end_events(
                                index=index
                            ):
                                yield end_evt

                    # Emit data-approval-request event for frontend
                    yield DataEventPayload(
                        type=APPROVAL_DATA_PART_TYPE,
                        data=[
                            _approval_item_to_data_part(item)
                            for item in event.approval_items
                        ],
                    )

            case (
                StreamEventType.MESSAGE_START
                | StreamEventType.MESSAGE_STOP
                | StreamEventType.DONE
            ):
                # Lifecycle events - no Vercel SSE emission needed
                pass

            case _:
                logger.warning("Unhandled unified event type", event_type=event.type)


@dataclasses.dataclass
class MutableToolPart:
    type: str
    tool_call_id: str
    state: Literal["input-available", "output-available", "output-error"]
    input: Any
    output: Any | None = None
    error_text: str | None = None
    # When the result row was recorded; the row itself merges into this part.
    completed_at: datetime | None = None

    def __post_init__(self) -> None:
        if isinstance(self.input, dict):
            self.input = strip_proxy_tool_metadata(self.input)

    def set_result(
        self,
        content: Any,
        structured_error: str | None = None,
        *,
        is_error: bool = False,
    ) -> None:
        """Set the tool result, detecting structured errors.

        Args:
            content: The tool output content.
            structured_error: Pre-extracted error from structured format.
            is_error: Whether the underlying SDK flagged this as an error.
        """
        error_text = structured_error or (
            (content if isinstance(content, str) else str(content))
            if is_error
            else None
        )
        if error_text:
            self.state = "output-error"
            self.output = None
            self.error_text = error_text
        else:
            self.state = "output-available"
            self.output = content
            self.error_text = None

    @classmethod
    def with_result(
        cls,
        type: str,
        tool_call_id: str,
        input: Any,
        content: Any,
        structured_error: str | None = None,
        *,
        is_error: bool = False,
    ) -> MutableToolPart:
        """Create a MutableToolPart with result already set."""
        error_text = structured_error or (
            (content if isinstance(content, str) else str(content))
            if is_error
            else None
        )
        if error_text:
            return cls(
                type=type,
                tool_call_id=tool_call_id,
                state="output-error",
                input=input,
                error_text=error_text,
            )
        return cls(
            type=type,
            tool_call_id=tool_call_id,
            state="output-available",
            input=input,
            output=content,
        )

    def _result_metadata(
        self, extra: ProviderMetadata | None
    ) -> ProviderMetadata | None:
        """Merge the completion time into the result's Tracecat metadata."""
        if self.completed_at is None:
            return extra
        tracecat = {
            **(extra or {}).get("tracecat", {}),
            "completed_at": self.completed_at.isoformat(),
        }
        return {**(extra or {}), "tracecat": tracecat}

    def to_ui_part(
        self, *, result_metadata: ProviderMetadata | None = None
    ) -> ToolUIPart:
        """Build the UI part, attaching ``result_metadata`` to a recorded result."""
        result_metadata = self._result_metadata(result_metadata)
        if self.state == "input-available":
            return ToolUIPartInputAvailable(
                type=self.type,
                toolCallId=self.tool_call_id,
                state="input-available",
                input=self.input,
            )
        if self.state == "output-available":
            available = ToolUIPartOutputAvailable(
                type=self.type,
                toolCallId=self.tool_call_id,
                state="output-available",
                input=self.input,
                output=self.output,
            )
            if result_metadata is not None:
                available["callProviderMetadata"] = result_metadata
            return available
        error = ToolUIPartOutputError(
            type=self.type,
            toolCallId=self.tool_call_id,
            state="output-error",
            input=self.input,
            errorText=self.error_text or "",
        )
        if result_metadata is not None:
            error["callProviderMetadata"] = result_metadata
        return error


@dataclasses.dataclass
class MutableMessage:
    id: str
    role: Literal["system", "user", "assistant"]
    parts: list[MutableToolPart | UIMessagePart]
    created_at: datetime | None = None
    author: dict[str, Any] | None = None


UIMessagesTA: pydantic.TypeAdapter[list[UIMessage]] = pydantic.TypeAdapter(
    list[UIMessage]
)


def _extract_approval_payload_from_message(
    message: ClaudeSDKMessage,
) -> list[ToolCallContent] | None:
    approvals: list[ToolCallContent] = []
    if isinstance(message, AssistantMessage):
        content = message.content
        if not isinstance(content, list) or not content:
            return None

        # Check for approval header as first text block
        first_block = content[0]
        if not isinstance(first_block, TextBlock):
            return None
        if first_block.text != APPROVAL_REQUEST_HEADER:
            return None

        # Extract tool calls from remaining blocks
        for block in content[1:]:
            if isinstance(block, ToolUseBlock):
                approvals.append(
                    ToolCallContent(
                        id=block.id,
                        name=block.name,
                        input=strip_proxy_tool_metadata(block.input or {}),
                    )
                )
        return approvals if approvals else None

    return None


def _iter_message_parts(
    message: ClaudeSDKMessage,
) -> Iterator[tuple[str, Any]]:
    if isinstance(message, AssistantMessage | UserMessage):
        content = message.content
        if isinstance(content, str):
            yield ("TextBlock", TextBlock(text=content))
        elif isinstance(content, list):
            for block in content:
                yield (type(block).__name__, block)


def _is_internal_interrupt_message(chat_message: ChatMessage) -> bool:
    """Check if message is an internal Claude Code SDK interrupt state.

    These are intermediate messages generated by the Claude Code SDK during
    tool interruption/approval flow that should not appear in the chat timeline:
    - tool_result with is_error=True and "doesn't want to take this action" content
    - Text messages with "[Request interrupted by user for tool use]"
    - Synthetic assistant messages (model="<synthetic>") with "No response requested."

    Args:
        chat_message: ChatMessage to check

    Returns:
        True if this is an internal interrupt message that should be filtered
    """
    message_data = chat_message.message
    if message_data is None:
        return False

    content: str | list[Any] | None = None
    if isinstance(message_data, AssistantMessage | UserMessage):
        content = message_data.content

    if content is None:
        return False

    # Check string content patterns (Claude SDK messages)
    if isinstance(content, str):
        if "[Request interrupted by user" in content:
            return True
        if content == "No response requested.":
            return True

    # Check list content patterns (Claude SDK messages with content blocks)
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                # Cast to dict[str, Any] for type checker - isinstance(part, dict)
                # only narrows to dict[Unknown, Unknown], but we know Claude SDK
                # content blocks are always dict[str, Any] at runtime
                part_dict = cast(dict[str, Any], part)
                part_type = part_dict.get("type")
                if part_type == "tool_result" and part_dict.get("is_error"):
                    text = str(part_dict.get("content", ""))
                    if "doesn't want to take this action" in text:
                        return True
                if part_type == "text":
                    text = part_dict.get("text", "")
                    if "[Request interrupted by user" in text:
                        return True
                    if text == "No response requested.":
                        return True
            # Handle typed Claude SDK blocks
            elif isinstance(part, TextBlock):
                if "[Request interrupted by user" in part.text:
                    return True
                if part.text == "No response requested.":
                    return True

    return False


def convert_chat_messages_to_ui(
    messages: list[ChatMessage],
) -> list[UIMessage]:
    """Convert persisted ChatMessage format to Vercel UIMessage format.

    Args:
        messages: List of ChatMessage objects from the database

    Returns:
        List of UIMessage objects for the Vercel AI SDK
    """
    mutable_messages: list[MutableMessage] = []
    tool_entries: dict[str, MutableToolPart] = {}
    has_pending_approval = any(
        message.kind == MessageKind.APPROVAL_REQUEST
        and message.approval is not None
        and message.approval.status == ApprovalStatus.PENDING
        for message in messages
    )
    # Denied calls record an error result for the model. Tag it so the UI shows
    # the denial rather than a tool error, even after the approval card is gone.
    denied_results: dict[str, ProviderMetadata] = {
        message.approval.tool_call_id: {
            "tracecat": {"approval": "rejected", "reason": message.approval.reason}
        }
        for message in messages
        if message.kind == MessageKind.APPROVAL_REQUEST
        and message.approval is not None
        and message.approval.status == ApprovalStatus.REJECTED
    }
    # A call approved with edited arguments ran with those, so show them.
    approved_overrides: dict[str, dict[str, Any]] = {
        message.approval.tool_call_id: override_args
        for message in messages
        if message.kind == MessageKind.APPROVAL_REQUEST
        and message.approval is not None
        and message.approval.status == ApprovalStatus.APPROVED
        and isinstance(message.approval.decision, dict)
        and isinstance(
            override_args := message.approval.decision.get("override_args"), dict
        )
    }

    for chat_message in messages:
        # Handle compaction status badges from DB (kind=COMPACTION)
        # These show when a conversation was compacted
        if chat_message.kind == MessageKind.COMPACTION and chat_message.compaction:
            compaction_data = chat_message.compaction
            # Create a system message with the compaction data part
            mutable_message = MutableMessage(
                id=chat_message.id,
                role="system",
                parts=[
                    DataUIPart(type=COMPACTION_DATA_PART_TYPE, data=compaction_data)
                ],
                created_at=chat_message.created_at,
            )
            mutable_messages.append(mutable_message)
            continue

        # Handle turn-cancelled markers from DB (kind=CANCELLED)
        # These render as the "stopped by user" divider in the timeline
        if chat_message.kind == MessageKind.CANCELLED:
            mutable_messages.append(
                MutableMessage(
                    id=chat_message.id,
                    role="system",
                    parts=[
                        DataUIPart(
                            type=CANCELLED_DATA_PART_TYPE,
                            data=chat_message.cancelled or {"reason": None},
                        )
                    ],
                    created_at=chat_message.created_at,
                )
            )
            continue

        # Agent-to-agent peer messages and completion notices never project as
        # `role: user` so they cannot split turns or impersonate human prompts.
        if chat_message.kind == MessageKind.PEER_MESSAGE and chat_message.peer_message:
            mutable_messages.append(
                MutableMessage(
                    id=chat_message.id,
                    role="system",
                    parts=[
                        DataUIPart(
                            type=PEER_MESSAGE_DATA_PART_TYPE,
                            data=chat_message.peer_message.model_dump(mode="json"),
                        )
                    ],
                    created_at=chat_message.created_at,
                )
            )
            continue

        if chat_message.kind == MessageKind.PEER_NOTICE and chat_message.peer_notice:
            mutable_messages.append(
                MutableMessage(
                    id=chat_message.id,
                    role="system",
                    parts=[
                        DataUIPart(
                            type=PEER_NOTICE_DATA_PART_TYPE,
                            data=chat_message.peer_notice.model_dump(mode="json"),
                        )
                    ],
                    created_at=chat_message.created_at,
                )
            )
            continue

        # Handle approval request bubbles from DB (kind=APPROVAL_REQUEST)
        # These are inserted by list_messages() when loading session history
        if chat_message.kind == MessageKind.APPROVAL_REQUEST and chat_message.approval:
            approval = chat_message.approval
            # Keep decided cards visible while their batch is still waiting.
            # Once no approvals are pending, the completed tool state makes the
            # approval card redundant.
            if approval.status != ApprovalStatus.PENDING and not has_pending_approval:
                continue
            # Create an assistant message with the approval data part
            # Normalize tool name for display
            tool_name = normalize_mcp_tool_name(approval.tool_name)
            approval_data = {
                "tool_call_id": approval.tool_call_id,
                "tool_name": tool_name,
                "args": approval.tool_call_args or {},
                "status": approval.status.value,
                "decision": approval.decision,
                "reason": approval.reason,
            }
            mutable_message = MutableMessage(
                id=chat_message.id,
                role="assistant",
                parts=[DataUIPart(type=APPROVAL_DATA_PART_TYPE, data=[approval_data])],
            )
            mutable_messages.append(mutable_message)
            continue

        # Skip approval decision bubbles (they don't render in UI)
        if chat_message.kind == MessageKind.APPROVAL_DECISION:
            continue

        message_data = chat_message.message

        if (channel_message := chat_message.channel_message) is not None:
            mutable_messages.append(
                MutableMessage(
                    id=chat_message.id,
                    role="user",
                    parts=[
                        DataUIPart(
                            type=CHANNEL_MESSAGE_DATA_PART_TYPE,
                            data=channel_message.model_dump(mode="json"),
                        )
                    ],
                    created_at=chat_message.created_at,
                    author=chat_message.author.model_dump(mode="json")
                    if chat_message.author
                    else None,
                )
            )
            continue

        # Skip internal interrupt messages from Claude Code SDK
        if _is_internal_interrupt_message(chat_message):
            continue

        # Extract message data from the ChatMessage schema
        message_id = chat_message.id

        # Determine role based on message type
        role: Literal["system", "user", "assistant"]
        if isinstance(message_data, AssistantMessage):
            role = "assistant"
        elif isinstance(message_data, UserMessage):
            role = "user"
        else:
            continue

        assert message_data is not None

        mutable_message = MutableMessage(
            id=message_id,
            role=role,
            parts=[],
            created_at=chat_message.created_at,
            author=chat_message.author.model_dump(mode="json")
            if chat_message.author
            else None,
        )
        approval_payload = _extract_approval_payload_from_message(message_data)

        for part_type, part in _iter_message_parts(message_data):
            if approval_payload:
                if part_type == "TextBlock" and part.text == APPROVAL_REQUEST_HEADER:
                    continue

            match part_type:
                case "TextBlock":
                    mutable_message.parts.append(
                        TextUIPart(type="text", text=part.text, state="done")
                    )

                case "ThinkingBlock":
                    mutable_message.parts.append(
                        ReasoningUIPart(
                            type="reasoning", text=part.thinking, state="done"
                        )
                    )

                case "ToolUseBlock":
                    if approval_payload:
                        continue
                    # Extract underlying tool name for execute_tool wrapper
                    tool_name = part.name
                    tool_input = part.input or {}
                    if part.name in {
                        "mcp__tracecat-registry__execute_tool",
                        "mcp__tracecat_registry__execute_tool",
                    } and isinstance(tool_input, dict):
                        tool_name = tool_input.get("tool_name", part.name)
                        tool_input = tool_input.get("args", tool_input)
                    # Normalize MCP registry prefix
                    tool_name = normalize_mcp_tool_name(tool_name)
                    tool_input = sanitize_agent_tool_input(
                        tool_name, approved_overrides.get(part.id, tool_input)
                    )
                    tool_part = MutableToolPart(
                        type=f"tool-{tool_name}",
                        tool_call_id=part.id,
                        state="input-available",
                        input=tool_input,
                    )
                    mutable_message.parts.append(tool_part)
                    tool_entries[part.id] = tool_part

                case "ToolResultBlock":
                    # Check for structured error format from MCP proxy
                    structured_error = _extract_structured_error(part.content)

                    existing = tool_entries.get(part.tool_use_id)
                    if existing is not None:
                        existing.set_result(
                            part.content, structured_error, is_error=part.is_error
                        )
                        existing.completed_at = chat_message.created_at
                    else:
                        # Create fallback part when no existing tool entry is found
                        tool_part = MutableToolPart.with_result(
                            type="tool-unknown",
                            tool_call_id=part.tool_use_id,
                            input={},
                            content=part.content,
                            structured_error=structured_error,
                            is_error=part.is_error,
                        )
                        mutable_message.parts.append(tool_part)
                        tool_entries[part.tool_use_id] = tool_part

                case _:
                    # Skip unknown part types (SystemPromptPart, UserPromptPart, etc.)
                    pass

        if approval_payload:
            mutable_message.parts.append(
                DataUIPart(
                    type=APPROVAL_DATA_PART_TYPE,
                    data=[
                        _approval_item_to_data_part(item) for item in approval_payload
                    ],
                )
            )

        if mutable_message.parts:
            mutable_messages.append(mutable_message)

    raw_messages: list[dict[str, Any]] = []
    for message in mutable_messages:
        parts: list[UIMessagePart] = []
        for part in message.parts:
            if isinstance(part, MutableToolPart):
                parts.append(
                    part.to_ui_part(
                        result_metadata=denied_results.get(part.tool_call_id)
                    )
                )
            else:
                parts.append(part)
        raw_message: dict[str, Any] = {
            "id": message.id,
            "role": message.role,
            "parts": parts,
        }
        metadata: dict[str, Any] = {}
        # Lets the UI tell how long a turn took once it reloads from history.
        if message.created_at is not None:
            metadata["created_at"] = message.created_at.isoformat()
        if message.author is not None:
            metadata["author"] = message.author
        if metadata:
            raw_message["metadata"] = metadata
        raw_messages.append(raw_message)

    return UIMessagesTA.validate_python(raw_messages)


_MIN_EPOCH_MS = 1_000_000_000_000


def _redis_stream_time_ms(stream_id: str) -> int | None:
    """Extract the server epoch millisecond timestamp from a Redis stream id."""
    ms_part, sep, _seq = stream_id.partition("-")
    if not sep or not ms_part.isascii() or not ms_part.isdigit():
        return None
    ts = int(ms_part)
    return ts if ts >= _MIN_EPOCH_MS else None


def _agent_chunk_payload(
    *,
    session_id: str,
    event_id: str,
    index: int,
    chunk: VercelSSEPayload,
    peer: str | None = None,
    stream_time_ms: int | None = None,
) -> AgentChunkEventPayload:
    data: AgentChunkData | PeerAgentChunkData
    if peer is not None and stream_time_ms is not None:
        data = TimedPeerAgentChunkData(
            session_id=session_id,
            event_id=event_id,
            index=index,
            chunk=chunk,
            peer=peer,
            stream_time_ms=stream_time_ms,
        )
    elif peer is not None:
        data = PeerAgentChunkData(
            session_id=session_id,
            event_id=event_id,
            index=index,
            chunk=chunk,
            peer=peer,
        )
    else:
        data = AgentChunkData(
            session_id=session_id,
            event_id=event_id,
            index=index,
            chunk=chunk,
        )
    return AgentChunkEventPayload(data=data)


async def _session_event_chunks(
    child_contexts: dict[uuid.UUID, VercelStreamContext],
    child_peers: dict[uuid.UUID, str],
    stream_event: StreamSessionEvent,
) -> AsyncIterator[tuple[AgentChunkEventPayload, VercelStreamContext]]:
    """Convert a child session event into addressed ``data-agent-chunk`` parts.

    Each child keeps its own context and its chunks form an independent UI
    message stream: a ``start`` chunk (``messageId`` = child session id) on first
    sight, then the child's parts. No ``finish`` is emitted; the parent's final
    tool result marks the child as complete.

    Yields each wrapped chunk with the child context that produced it, so the
    caller can apply that context's repair-frame accounting.
    """
    session_id = str(stream_event.session_id)
    event_id = stream_event.event_id
    if stream_event.peer is not None:
        child_peers[stream_event.session_id] = stream_event.peer
    peer = child_peers.get(stream_event.session_id)
    stream_time_ms = (
        _redis_stream_time_ms(stream_event.id) if peer is not None else None
    )
    index = 0

    def wrap(chunk: VercelSSEPayload) -> AgentChunkEventPayload:
        nonlocal index
        payload = _agent_chunk_payload(
            session_id=session_id,
            event_id=event_id,
            index=index,
            chunk=chunk,
            peer=peer,
            stream_time_ms=stream_time_ms,
        )
        index += 1
        return payload

    child_context = child_contexts.get(stream_event.session_id)
    if child_context is None:
        child_context = VercelStreamContext(message_id=session_id)
        child_contexts[stream_event.session_id] = child_context
        yield wrap(StartEventPayload(messageId=session_id)), child_context

    child_context.part_id_seed = event_id
    async for chunk in child_context.handle_event(stream_event.event):
        yield wrap(chunk), child_context


async def sse_vercel(
    events: AsyncIterable[StreamEvent],
    *,
    message_id: str | None,
    resume_from: str | None = None,
) -> AsyncIterable[str]:
    """Stream Redis events as Vercel AI SDK frames without persisting adapter output.

    ``message_id`` is the stable assistant-bubble id (``session_id:curr_run_id``)
    so reconnects within a turn resume the same bubble instead of spawning a new
    one. It is omitted for terminal reconnects where no run id can be resolved.

    Each Redis entry can fan out to many Vercel frames, so frames carry a
    composite ``id: {redis_id}:{frame_index}`` that the browser sends back as
    ``Last-Event-ID``. On resume we re-fan the cursor entry and drop the frames
    the client already saw (``resume_from``).
    """

    context = VercelStreamContext(message_id=message_id)
    # One context per child session: part ids and part states are per-session,
    # so sharing the root context would let children collide with each other.
    child_contexts: dict[uuid.UUID, VercelStreamContext] = {}
    child_peers: dict[uuid.UUID, str] = {}
    resume_cursor = parse_vercel_frame_cursor(resume_from)

    # Composite-id state: the Redis id of the entry currently fanning out and a
    # per-entry frame counter. emit() omits id: when redis_id is None.
    redis_id: str | None = None
    frame_index = 0
    end_event_id: str | None = None

    def emit(
        payload: VercelSSEPayload, source: VercelStreamContext = context
    ) -> str | None:
        nonlocal frame_index
        # Repair frames (a part-start the handler synthesized on resume because
        # the real start was before the cursor) did not exist in the original
        # stream. Always emit them and do NOT consume a frame index, so the real
        # frames keep their original indices and the drop math stays correct.
        # They carry no id: the client never needs to resume *to* a synthesized
        # frame, and reusing the next real frame's id would collide.
        if source.repair_frames > 0:
            source.repair_frames -= 1
            return format_sse(payload)
        sse_id = f"{redis_id}:{frame_index}" if redis_id else None
        current_frame_index = frame_index
        frame_index += 1
        # Drop frames at or before the resume cursor within its entry: the client
        # already rendered them.
        if (
            resume_cursor is not None
            and redis_id == resume_cursor.redis_id
            and current_frame_index <= resume_cursor.frame_index
        ):
            return None
        return format_sse(payload, sse_id)

    try:
        # 1. Start of the message stream
        if message_id is not None:
            yield format_sse(StartEventPayload(messageId=message_id))

        # 2. Process events from Redis stream
        async for stream_event in events:
            match stream_event:
                case StreamDelta(id=delta_id, event=agent_event):
                    redis_id, frame_index = delta_id, 0
                    # Process agent stream events (PartStartEvent, PartDeltaEvent, etc.)
                    async for msg in context.handle_event(agent_event):
                        if frame := emit(msg):
                            yield frame
                case StreamSessionEvent(id=entry_id):
                    redis_id, frame_index = entry_id, 0
                    async for msg, child_context in _session_event_chunks(
                        child_contexts, child_peers, stream_event
                    ):
                        if frame := emit(msg, child_context):
                            yield frame
                case StreamKeepAlive():
                    yield StreamKeepAlive.sse()
                case StreamError(error=error):
                    # Stream error - emit as text component
                    error_part_id = f"msg_{uuid.uuid4().hex}"
                    msg = StreamError.format(error)
                    yield format_sse(TextStartEventPayload(id=error_part_id))
                    yield format_sse(TextDeltaEventPayload(id=error_part_id, delta=msg))
                    yield format_sse(TextEndEventPayload(id=error_part_id))
                    yield format_sse(ErrorEventPayload(errorText=msg))
                case StreamEnd(id=end_id):
                    # End of stream marker from Redis
                    logger.debug("End-of-stream marker from Redis")
                    end_event_id = f"tracecat:end:{end_id}"
                    break

        # 3. Finalize any open parts at the end of the stream.
        # These post-StreamEnd frames inherit the previous entry's redis_id, so a
        # composite-cursor resume could reopen an empty part. Safe today: /stream
        # forces 0-0 replay (resume_from=None). Give them a sentinel id before
        # enabling composite resume here.
        for message in context.collect_current_part_end_events():
            if frame := emit(message):
                yield frame

        # Use the same finalization as the root, but only after an explicit end
        # marker. A disconnected reader must leave child parts open for replay.
        # Synthetic closing chunks have no cursor; the marker supplies stable
        # dedupe keys so a full replay closes each child part exactly once.
        if end_event_id is not None:
            for session_id, child_context in child_contexts.items():
                peer = child_peers.get(session_id)
                for index, chunk in enumerate(
                    child_context.collect_current_part_end_events()
                ):
                    yield format_sse(
                        _agent_chunk_payload(
                            session_id=str(session_id),
                            event_id=end_event_id,
                            index=index,
                            chunk=chunk,
                            peer=peer,
                        )
                    )

    except Exception as e:
        # 4. Handle errors
        logger.error("Error in Vercel SSE stream", error=str(e))
        yield format_sse(ErrorEventPayload(errorText=str(e)))
        raise e
    finally:
        # 5. Finish the message and terminate the stream
        logger.debug("Finishing Vercel SSE stream")
        yield format_sse(FinishEventPayload())
        yield "data: [DONE]\n\n"
