"""Lightweight types for agent sandbox communication."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_core import ArgsKwargs

from tracecat.agent.subagents import AgentSubagentsConfig
from tracecat.integrations.schemas import MCPToolStatus

if TYPE_CHECKING:
    from tracecat.agent.types import AgentConfig


def read_reasoning_effort_as_enable_thinking(data: Any) -> Any:
    """Replace a ``reasoning_effort`` key from newer app versions with ``enable_thinking``.

    For ``mode="before"`` validators on configs that cross Temporal boundaries,
    so this version can run payloads that a newer worker wrote. ``"off"`` maps to
    ``False``; any other level, or null, maps to ``True``. An explicit
    ``enable_thinking`` key takes precedence. Pydantic dataclass constructors
    pass ``ArgsKwargs``, whose keyword arguments are mapped the same way.
    """
    if isinstance(data, ArgsKwargs):
        if data.kwargs is None:
            return data
        return ArgsKwargs(
            data.args, read_reasoning_effort_as_enable_thinking(data.kwargs)
        )
    if not isinstance(data, dict) or "reasoning_effort" not in data:
        return data
    data = dict(data)
    reasoning_effort = data.pop("reasoning_effort")
    data.setdefault("enable_thinking", reasoning_effort != "off")
    return data


def drop_preset_id(data: Any) -> Any:
    """Drop a ``preset_id`` key that newer app versions write.

    For ``mode="before"`` validators on configs that cross Temporal boundaries,
    so this version can run payloads that a newer worker wrote. This version
    neither uses nor re-emits the key.
    """
    if not isinstance(data, dict) or "preset_id" not in data:
        return data
    return {key: value for key, value in data.items() if key != "preset_id"}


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

    model_config = ConfigDict(extra="forbid")

    # Model
    model_name: str
    model_provider: str
    # Preserve the selected custom-provider catalog row through sandbox startup so
    # direct passthrough credentials can be resolved per agent, including subagents.
    catalog_id: uuid.UUID | None = None
    base_url: str | None = None
    passthrough: bool = False
    # Set by the executor from the catalog row; unset in activity input.
    max_input_tokens: int | None = Field(default=None)
    """Context window of the model in tokens, when its catalog row has one."""
    max_output_tokens: int | None = Field(default=None)
    """Most tokens the model may emit per request, when its catalog row has one."""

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
    enable_thinking: bool = True
    """Whether to enable extended thinking for the Claude Code CLI."""
    enable_internet_access: bool = False
    """Whether to enable internet access tools (WebSearch, WebFetch)."""

    @model_validator(mode="before")
    @classmethod
    def read_reasoning_effort(cls, data: Any) -> Any:
        """Accept activity inputs that a newer worker scheduled."""
        return drop_preset_id(read_reasoning_effort_as_enable_thinking(data))

    @classmethod
    def from_agent_config(cls, config: AgentConfig) -> SandboxAgentConfig:
        """Create from a full AgentConfig (Pydantic model).

        This extracts only the fields needed for sandbox execution.

        Args:
            config: AgentConfig instance (or any object with matching attributes).
        """
        return cls(
            model_name=config.model_name,
            model_provider=config.model_provider,
            catalog_id=config.catalog_id,
            base_url=config.base_url,
            passthrough=config.passthrough,
            instructions=config.instructions,
            tool_approvals=config.tool_approvals,
            mcp_servers=config.mcp_servers,
            agents=config.agents,
            output_type=config.output_type,
            enable_thinking=config.enable_thinking,
            enable_internet_access=config.enable_internet_access,
        )


class SandboxSubagentConfig(BaseModel):
    """Fully resolved subagent configuration for sandbox execution.

    The trusted workflow resolves preset references, discovers tools, and mints
    scope-specific tokens before this reaches the sandbox runtime.
    """

    model_config = ConfigDict(extra="forbid")

    alias: str
    description: str
    prompt: str
    config: SandboxAgentConfig
    mcp_auth_token: str
    model_route: str | None = None
    max_turns: int | None = None
    allowed_actions: dict[str, MCPToolDefinition] | None = None
