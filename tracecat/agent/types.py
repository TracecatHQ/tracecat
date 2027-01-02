from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, Literal

import pydantic
from claude_agent_sdk.types import Message as ClaudeSDKMessage
from pydantic import Discriminator, TypeAdapter, model_validator

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.common.stream_types import ToolCallContent
from tracecat.agent.common.types import (
    MCPServerConfig,
    read_enable_thinking_as_reasoning_effort,
)
from tracecat.agent.constants import (
    AGENT_TIMEOUT_SECONDS_DEFAULT,
    AGENT_TIMEOUT_SECONDS_FLOOR,
)
from tracecat.agent.resources.types import ResourceBinding
from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.agent.subagents import AgentSubagentsConfig
from tracecat.config import (
    TRACECAT__AGENT_MAX_RETRIES,
    TRACECAT__AGENT_SANDBOX_TIMEOUT,
)

CustomToolList = list[Any]


def clamp_agent_timeout_seconds(timeout_seconds: int | None) -> int:
    """Clamp an agent timeout to the deployment bounds.

    ``None`` inherits the hardcoded default; explicit values clamp to
    [floor, ceiling]. A lower ceiling caps both. Never rejects.
    """
    ceiling = TRACECAT__AGENT_SANDBOX_TIMEOUT
    if timeout_seconds is None:
        return min(AGENT_TIMEOUT_SECONDS_DEFAULT, ceiling)
    floor = min(AGENT_TIMEOUT_SECONDS_FLOOR, ceiling)
    return min(max(timeout_seconds, floor), ceiling)


def granted_tool_tunnels(
    tool_tunnels: Mapping[str, str] | None, granted: Collection[str] | None
) -> dict[str, str] | None:
    """Keep only the tool tunnels of tools the agent has.

    Tool grants change through actions, skills, namespace filters and run-time
    action overrides, so a preset's saved map can name a tool the agent no
    longer has. That tunnel has no effect, and keeping it would fail the tool
    build.
    """
    allowed = set(granted or ())
    kept = {
        name: tunnel for name, tunnel in (tool_tunnels or {}).items() if name in allowed
    }
    return kept or None


def apply_preset_overrides(
    preset_config: AgentConfig, overrides: AgentConfig | None
) -> AgentConfig:
    """Layer a workflow action's overrides onto its preset's configuration.

    Override actions and output type replace the preset's, and override
    instructions follow the preset's. Tool tunnels are then pruned against the
    final actions, since an override can re-add a tool the preset's skills no
    longer grant.
    """
    config = replace(preset_config)
    if overrides is not None:
        if overrides.actions:
            config.actions = overrides.actions
        if overrides.instructions:
            config.instructions = (
                f"{config.instructions}\n{overrides.instructions}"
                if config.instructions
                else overrides.instructions
            )
        if overrides.output_type is not None:
            config.output_type = overrides.output_type
    config.tool_tunnels = granted_tool_tunnels(config.tool_tunnels, config.actions)
    return config


class StreamKey(str):
    def __new__(
        cls,
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        stream_id: uuid.UUID | None = None,
    ) -> StreamKey:
        base = f"agent-stream:{workspace_id}:{session_id}"
        return super().__new__(
            cls,
            f"{base}:{stream_id}" if stream_id else base,
        )


ClaudeSDKMessageTA: TypeAdapter[ClaudeSDKMessage] = TypeAdapter(ClaudeSDKMessage)

type OutputType = (
    Literal[
        "bool",
        "float",
        "int",
        "str",
        "list[bool]",
        "list[float]",
        "list[int]",
        "list[str]",
    ]
    | dict[str, Any]
)


@pydantic.dataclasses.dataclass(kw_only=True, slots=True)
class AgentConfig:
    """Configuration for an agent."""

    # Model
    model_name: str
    model_provider: str
    catalog_id: uuid.UUID | None = None
    """Catalog row backing this model selection. Only a catalog row lets
    credentials fall back to the organization's; see
    ``provider_key.resolution.resolve_provider_credentials``."""
    base_url: str | None = None
    passthrough: bool = False
    preset_id: uuid.UUID | None = None
    """Preset this config was built from, whose bound provider key its runs use."""
    # Agent
    instructions: str | None = None
    output_type: str | dict[str, Any] | None = None
    # Tools
    actions: list[str] | None = None
    namespaces: list[str] | None = None
    tool_approvals: dict[str, bool] | None = None
    tool_tunnels: dict[str, str] | None = None
    # MCP
    model_settings: dict[str, Any] | None = None
    mcp_servers: list[MCPServerConfig] | None = None
    # Subagents
    agents: AgentSubagentsConfig = field(default_factory=AgentSubagentsConfig)
    retries: int = TRACECAT__AGENT_MAX_RETRIES
    deps_type: type[Any] | None = None
    custom_tools: CustomToolList | None = None
    # Sandbox
    reasoning_effort: ReasoningLevel | None = None
    enable_internet_access: bool = False
    resolved_skills: list[ResolvedSkillRef] | None = None
    builtin_skills: list[str] | None = None
    """Server-owned image asset keys for the platform skill plugin.

    The executor resolves these through the platform catalog, independently of
    workspace ``resolved_skills``. Asset contents are pinned by the executor
    image; no host paths or user-supplied origin claims cross this boundary.
    """
    resource_bindings: list[ResourceBinding] | None = None
    """Tables and cases the agent may use through generated, pinned tools."""
    refuse_tool_calls: str | None = None
    """When set, every tool call of the turn is refused with this reason.
    The tools stay listed, so the turn's prompt prefix is unchanged."""
    builtin_tool_recorder: str | None = None
    """Internal tool every built-in tool call is reported to after it runs.
    Its reply is shown to the agent with the call's result."""
    subagent_internal_tools: list[str] | None = None
    """Internal tools granted to this agent's session that its subagents get
    too. Every other granted internal tool stays the root's alone."""
    subagent_actions: list[str] | None = None
    """Registry actions every subagent gets on top of its own."""
    subagent_denied_actions: list[str] | None = None
    """Registry actions no subagent may call, whatever its own config allows.
    A pinned resource tool that runs one of them is withheld too."""

    @model_validator(mode="before")
    @classmethod
    def read_enable_thinking(cls, data: Any) -> Any:
        """Accept Temporal payloads that an older worker wrote."""
        return read_enable_thinking_as_reasoning_effort(data)


# --- Tool Types (Harness-Agnostic) ---


@dataclass(kw_only=True, slots=True)
class Tool:
    """Harness-agnostic tool definition.

    Uses canonical action names with dots throughout.

    Canonical names are used for:
    - JWT token authorization (mcp/executor.py checks canonical names)
    - Proxy server tool creation (expects canonical names, converts internally)
    - UX display and configuration
    """

    name: str
    """Canonical action name with dots (e.g., 'core.cases.list_cases')."""

    description: str
    """Human-readable description of what the tool does."""

    parameters_json_schema: dict[str, Any]
    """JSON schema for tool parameters."""

    requires_approval: bool = False
    """Whether this tool requires human approval before execution."""


# --- Deferred Tool Types (Harness-Agnostic) ---


@dataclass(kw_only=True)
class ToolApproved:
    """Indicates that a tool call has been approved for execution."""

    override_args: dict[str, Any] | None = None
    """Optional arguments to use instead of the original arguments."""

    kind: Literal["tool-approved"] = "tool-approved"


@dataclass(kw_only=True)
class ToolDenied:
    """Indicates that a tool call has been denied."""

    message: str = "The tool call was denied."
    """Message to return to the model explaining the denial."""

    kind: Literal["tool-denied"] = "tool-denied"


DeferredToolApprovalResult = Annotated[ToolApproved | ToolDenied, Discriminator("kind")]
"""Result for a tool call that required human-in-the-loop approval."""


@dataclass(kw_only=True)
class DeferredToolRequests:
    """Harness-agnostic deferred tool requests.

    Represents tool calls that require approval or external execution
    before the agent can continue. Uses ToolCallContent for a harness-agnostic
    representation of tool calls.
    """

    approvals: list[ToolCallContent] = field(default_factory=list)
    """Tool calls that require human-in-the-loop approval."""

    calls: list[ToolCallContent] = field(default_factory=list)
    """Tool calls that require external execution."""

    metadata: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Metadata for deferred tool calls, keyed by tool_call_id."""


@dataclass(kw_only=True)
class DeferredToolResults:
    """Harness-agnostic deferred tool results.

    Results for deferred tool calls from a previous run. The tool call IDs
    must match those from the DeferredToolRequests output.
    """

    approvals: dict[str, bool | ToolApproved | ToolDenied] = field(default_factory=dict)
    """Map of tool call IDs to approval results (True = approved, or ToolApproved/ToolDenied)."""

    calls: dict[str, Any] = field(default_factory=dict)
    """Map of tool call IDs to results for externally executed tools."""
