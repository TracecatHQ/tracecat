"""Lightweight types for agent sandbox communication."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict, TypeGuard

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import ArgsKwargs

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import DEFAULT_REASONING_EFFORT
from tracecat.agent.subagents import AgentSubagentsConfig
from tracecat.integrations.schemas import MCPToolStatus

if TYPE_CHECKING:
    from tracecat.agent.types import AgentConfig


_LEGACY_FLAG_ADAPTER = TypeAdapter(bool)

ENABLE_THINKING_ON_LEVEL = ReasoningLevel.HIGH
"""Level a legacy ``enable_thinking: true`` runs at; Claude Code defaulted to it."""


def read_enable_thinking_as_reasoning_effort(data: object) -> object:
    """Replace a legacy ``enable_thinking`` key with ``reasoning_effort``.

    The flag coerces as the old boolean did: true is high, false is off, null is
    unset. An explicit ``reasoning_effort`` wins.
    """
    if isinstance(data, ArgsKwargs):
        if data.kwargs is None:
            return data
        mapped = read_enable_thinking_as_reasoning_effort(data.kwargs)
        return ArgsKwargs(
            data.args, mapped if isinstance(mapped, dict) else data.kwargs
        )
    if not isinstance(data, dict) or "enable_thinking" not in data:
        return data
    data = dict(data)
    if (enable_thinking := data.pop("enable_thinking")) is None:
        return data
    try:
        level = (
            ENABLE_THINKING_ON_LEVEL
            if _LEGACY_FLAG_ADAPTER.validate_python(enable_thinking)
            else ReasoningLevel.OFF
        )
    except ValidationError:
        # Let field validation reject a value the old boolean field rejected.
        level = enable_thinking
    data.setdefault("reasoning_effort", level)
    return data


class MCPHttpServerConfig(TypedDict):
    """Configuration for a user-defined MCP server over HTTP/SSE.

    Users can connect custom MCP servers to their agents - whether running as
    Docker containers, local processes, or remote services. The server must
    expose an HTTP or SSE endpoint.

    Example:
        {
            "name": "internal-tools",
            "url": "http://host.docker.internal:8080",
            "transport": "http",
            "headers": {"Authorization": "Bearer ${{ SECRETS.internal.API_KEY }}"}
        }
    """

    type: NotRequired[Literal["http"]]
    """Discriminator for HTTP-based MCP configs. Defaults to 'http' when omitted."""

    name: str
    """Required: Unique identifier for the server. Tools will be prefixed with mcp__{name}__."""

    url: str
    """Required: HTTP/SSE endpoint URL for the MCP server."""

    headers: NotRequired[dict[str, str]]
    """Optional: Auth headers (can reference Tracecat secrets).

    Only populated when the config has been resolved at the trusted edge for
    immediate use. Boundary-crossing configs omit this field; the trusted
    caller re-resolves secrets per use via the source ``id``.
    """

    transport: NotRequired[Literal["http", "sse"]]
    """Optional: Transport type. Defaults to 'http'."""

    timeout: NotRequired[int]
    """Optional: Request timeout in seconds."""

    id: NotRequired[str]
    """Optional: UUID of the source ``mcp_integrations`` row this config was
    resolved from. Set when produced by ``AgentPresetService`` resolvers so
    callers can re-resolve secrets per use without re-listing integrations."""

    tools: NotRequired[list[MCPServerToolSummary]]
    """Optional explicit tool subset. Absence preserves the existing
    whole-integration behavior."""

    tunnel_id: NotRequired[str]
    """Optional: UUID of the workspace tunnel every request goes through."""

    tunnel_proxy: NotRequired[str]
    """Optional: Tunnel gateway proxy URL carrying a short-lived token.

    Only populated at the trusted edge for immediate use, like ``headers``.
    Discovery drops any value a caller sends and mints its own."""


class MCPServerToolSummary(TypedDict):
    """Non-secret summary of a verified user MCP tool."""

    name: str
    description: NotRequired[str | None]
    enabled: NotRequired[bool]
    requires_approval: NotRequired[bool]
    status: NotRequired[MCPToolStatus]


class MCPStdioServerConfig(TypedDict):
    """Configuration for a stdio MCP server."""

    type: Literal["stdio"]
    name: str
    command: str
    args: NotRequired[list[str]]
    env: NotRequired[dict[str, str]]
    """Optional: Process env vars. Treated as secrets; omitted at
    boundary-crossing producers — re-resolved at the trusted edge."""
    timeout: NotRequired[int]
    id: NotRequired[str]
    """Optional: UUID of the source ``mcp_integrations`` row this config was
    resolved from. See :class:`MCPHttpServerConfig.id`."""

    tools: NotRequired[list[MCPServerToolSummary]]
    """Optional, non-secret tool summaries from the latest successful
    verification. Used by runtimes that cannot rediscover stdio tools cheaply
    before the server process is available."""


MCPServerConfig = MCPHttpServerConfig | MCPStdioServerConfig


def is_stdio_mcp_server(config: MCPServerConfig) -> TypeGuard[MCPStdioServerConfig]:
    """Narrow a generic ``MCPServerConfig`` to its stdio variant."""
    return config.get("type") == "stdio"


def has_stdio_mcp_server(mcp_servers: list[MCPServerConfig] | None) -> bool:
    """Return whether a config contains a stdio MCP server."""
    return any(is_stdio_mcp_server(server) for server in mcp_servers or ())


def requires_sandbox_internet_access(
    *,
    config: SandboxAgentConfig,
    subagents: list[SandboxSubagentConfig],
) -> bool:
    """Return the effective sandbox network requirement for a runtime turn."""
    if config.enable_internet_access or has_stdio_mcp_server(config.mcp_servers):
        return True
    return any(
        subagent.config.enable_internet_access
        or has_stdio_mcp_server(subagent.config.mcp_servers)
        for subagent in subagents
    )


def is_http_mcp_server(config: MCPServerConfig) -> TypeGuard[MCPHttpServerConfig]:
    """Narrow a generic ``MCPServerConfig`` to its HTTP variant.

    HTTP is the default discriminator (the ``type`` key is optional on
    ``MCPHttpServerConfig`` and defaults to ``"http"``), so configs without
    an explicit ``type`` are treated as HTTP for backwards compatibility.
    """
    return config.get("type", "http") == "http"


@dataclass(frozen=True, slots=True)
class SessionLine:
    """One raw Claude Code JSONL session line, as the runtime read it."""

    line: str
    internal: bool = False
    """True for rows hidden from the chat timeline."""


@dataclass(kw_only=True, slots=True)
class MCPToolDefinition:
    """Tool definition for MCP proxy server.

    Contains all information needed to expose a tool to an agent runtime
    without database access.
    """

    name: str
    """Action name, e.g., 'core.http_request'."""

    description: str
    """Human-readable description of what the tool does."""

    parameters_json_schema: dict[str, Any]
    """JSON Schema for the tool's input parameters."""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MCPToolDefinition:
        """Construct from dict (orjson parsed)."""
        return cls(
            name=data["name"],
            description=data["description"],
            parameters_json_schema=data["parameters_json_schema"],
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for orjson serialization."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters_json_schema": self.parameters_json_schema,
        }


class SandboxAgentConfig(BaseModel):
    """Minimal agent configuration for sandbox execution.

    This is a lightweight version of AgentConfig that contains only
    the fields needed by the sandboxed runtime.
    """

    # Workers of different versions share task queues during a rollout.
    # Nested AgentSubagentsConfig/AttachedSubagentRef still forbid unknown keys.
    model_config = ConfigDict(extra="ignore")

    # Model
    model_name: str
    model_provider: str
    # Preserve the selected custom-provider catalog row through sandbox startup so
    # direct passthrough credentials can be resolved per agent, including subagents.
    catalog_id: uuid.UUID | None = None
    base_url: str | None = None
    passthrough: bool = False
    # Off the wire when None: the release before named keys drops only a set key.
    preset_id: uuid.UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    """Preset whose bound provider key this agent's direct route uses."""
    # Set by the executor from the catalog row; unset in activity input.
    max_input_tokens: int | None = Field(default=None)
    """Context window of the model in tokens, when its catalog row has one."""
    max_output_tokens: int | None = Field(default=None)
    """Most tokens the model may emit per request, when its catalog row has one."""
    target_model_name: str | None = Field(default=None)
    """Provider model a cloud row's requests reach, when its metadata names one."""

    # Agent
    instructions: str | None = None

    # Tools
    tool_approvals: dict[str, bool] | None = None
    """Map of action names to whether they require approval."""

    # MCP
    mcp_servers: list[MCPServerConfig] | None = None
    """User-defined MCP servers to connect to."""

    # Subagents
    agents: AgentSubagentsConfig = Field(default_factory=AgentSubagentsConfig)
    """Canonical agents config for sandbox transport."""

    # Output
    output_type: str | dict[str, Any] | None = None
    """Expected output type for structured outputs (e.g., "int", "str", or a JSON schema dict)."""

    # Sandbox
    reasoning_effort: ReasoningLevel = Field(default=DEFAULT_REASONING_EFFORT)
    """Resolved reasoning effort for sandbox execution (defaults to medium)."""
    enable_internet_access: bool = False
    """Whether to enable internet access tools (WebSearch, WebFetch)."""
    refuse_tool_calls: str | None = Field(default=None)
    """When set, every tool call of the turn is refused with this reason."""
    builtin_tool_recorder: str | None = Field(default=None)
    """Internal tool every built-in tool call is reported to after it runs."""

    @model_validator(mode="before")
    @classmethod
    def read_enable_thinking(cls, data: Any) -> Any:
        """Accept activity inputs that older workers scheduled."""
        return read_enable_thinking_as_reasoning_effort(data)

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def _default_null_reasoning_effort(cls, value: Any) -> Any:
        """Coerce an explicit null reasoning effort to the sandbox default."""
        return DEFAULT_REASONING_EFFORT if value is None else value

    @classmethod
    def from_agent_config(cls, config: AgentConfig) -> SandboxAgentConfig:
        """Create from a full AgentConfig (Pydantic model).

        This extracts only the fields needed for sandbox execution.

        Args:
            config: AgentConfig instance (or any object with matching attributes).
        """
        return cls.model_validate(
            {
                "model_name": config.model_name,
                "model_provider": config.model_provider,
                "catalog_id": config.catalog_id,
                "base_url": config.base_url,
                "passthrough": config.passthrough,
                "preset_id": config.preset_id,
                "instructions": config.instructions,
                "tool_approvals": config.tool_approvals,
                "mcp_servers": config.mcp_servers,
                "agents": config.agents,
                "output_type": config.output_type,
                "reasoning_effort": config.reasoning_effort,
                "enable_internet_access": config.enable_internet_access,
                "refuse_tool_calls": config.refuse_tool_calls,
                "builtin_tool_recorder": config.builtin_tool_recorder,
            }
        )


class SandboxSubagentConfig(BaseModel):
    """Fully resolved subagent configuration for sandbox execution.

    The trusted workflow resolves preset references, discovers tools, and mints
    scope-specific tokens before this reaches the sandbox runtime.
    """

    model_config = ConfigDict(extra="ignore")

    alias: str
    description: str
    prompt: str
    config: SandboxAgentConfig
    mcp_auth_token: str
    model_route: str | None = None
    max_turns: int | None = None
    allowed_actions: dict[str, MCPToolDefinition] | None = None
