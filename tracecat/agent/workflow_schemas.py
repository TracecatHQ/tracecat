"""Workflow-safe schemas for agent configuration.

These models avoid importing agent runtime dependencies so they can be used
across Temporal workflow/activity boundaries predictably.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Discriminator, Field, model_validator

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.common.types import read_enable_thinking_as_reasoning_effort
from tracecat.agent.resources.types import ResourceBinding
from tracecat.agent.skill.types import SkillOrigin
from tracecat.agent.subagents import AgentSubagentsConfig
from tracecat.integrations.schemas import MCPToolStatus


def _normalize_legacy_mcp_server_payload(value: Any) -> Any:
    """Backfill the HTTP discriminator for MCP configs recorded before payload split."""
    if not isinstance(value, dict):
        return value

    match value:
        case {"type": str()}:
            return value
        case {"url": str()}:
            return {"type": "http", **value}
        case _:
            return value


class MCPHttpServerConfigPayload(BaseModel):
    """Workflow-safe HTTP/SSE MCP server config."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["http"] = Field(default="http")
    name: str
    url: str
    headers: dict[str, str] | None = Field(default=None)
    transport: Literal["http", "sse"] | None = Field(default=None)
    timeout: int | None = Field(default=None)
    id: str | None = Field(default=None)
    """UUID of the source ``mcp_integrations`` row. Lets trusted callers
    re-resolve secrets per use without carrying them through workflow
    history."""
    tools: list[MCPServerToolSummaryPayload] | None = Field(default=None)
    """Explicit non-secret tool subset granted by attached skills."""
    tunnel_id: str | None = Field(default=None)
    """UUID of the workspace tunnel every request to this server goes through."""


class MCPServerToolSummaryPayload(BaseModel):
    """Workflow-safe, non-secret summary of a verified user MCP tool."""

    model_config = ConfigDict(extra="ignore")

    name: str
    description: str | None = Field(default=None)
    enabled: bool = Field(default=True)
    requires_approval: bool = Field(default=False)
    status: MCPToolStatus = Field(default="available")


class MCPStdioServerConfigPayload(BaseModel):
    """Workflow-safe stdio MCP server config."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["stdio"] = Field(default="stdio")
    name: str
    command: str
    args: list[str] | None = Field(default=None)
    env: dict[str, str] | None = Field(default=None)
    timeout: int | None = Field(default=None)
    id: str | None = Field(default=None)
    """UUID of the source ``mcp_integrations`` row. See
    :class:`MCPHttpServerConfigPayload.id`."""
    tools: list[MCPServerToolSummaryPayload] | None = Field(default=None)
    """Latest verified stdio tool summaries. Non-secret and safe for workflow
    history."""


type MCPServerConfigPayload = Annotated[
    MCPHttpServerConfigPayload | MCPStdioServerConfigPayload,
    Discriminator("type"),
]


class ResolvedSkillRefPayload(BaseModel):
    """Workflow-safe resolved skill version reference."""

    model_config = ConfigDict(extra="ignore")

    origin: Literal[SkillOrigin.WORKSPACE] = Field(default=SkillOrigin.WORKSPACE)
    skill_id: uuid.UUID
    skill_name: str
    skill_version_id: uuid.UUID
    manifest_sha256: str


class AgentConfigPayload(BaseModel):
    """Workflow-safe agent config payload.

    This intentionally contains only JSON-safe fields needed across Temporal
    boundaries. Runtime-only fields like deps_type and custom_tools are omitted.
    """

    # Workers of different versions share task queues during a rollout. Nested
    # AgentSubagentsConfig/AttachedSubagentRef and ResourceBinding still forbid.
    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_workflow_history(cls, value: Any) -> Any:
        """Accept the ``enable_thinking`` key that older workers write and MCP
        servers recorded without a ``type``."""
        if not isinstance(value, dict):
            return value

        # Copy so normalizing mcp_servers never mutates the caller's dict.
        normalized = read_enable_thinking_as_reasoning_effort(dict(value))
        if isinstance(normalized, dict) and isinstance(
            mcp_servers := normalized.get("mcp_servers"), list
        ):
            normalized["mcp_servers"] = [
                _normalize_legacy_mcp_server_payload(server) for server in mcp_servers
            ]
        return normalized

    model_name: str
    model_provider: str
    catalog_id: uuid.UUID | None = Field(default=None)
    base_url: str | None = Field(default=None)
    passthrough: bool = Field(default=False)
    instructions: str | None = Field(default=None)
    output_type: str | dict[str, Any] | None = Field(default=None)
    actions: list[str] | None = Field(default=None)
    namespaces: list[str] | None = Field(default=None)
    tool_approvals: dict[str, bool] | None = Field(default=None)
    tool_tunnels: dict[str, str] | None = Field(default=None)
    model_settings: dict[str, Any] | None = Field(default=None)
    mcp_servers: list[MCPServerConfigPayload] | None = Field(default=None)
    agents: AgentSubagentsConfig = Field(default_factory=AgentSubagentsConfig)
    retries: int
    reasoning_effort: ReasoningLevel | None = Field(default=None)
    enable_internet_access: bool = Field(default=False)
    resolved_skills: list[ResolvedSkillRefPayload] | None = Field(default=None)
    builtin_skills: list[str] | None = Field(default=None)
    resource_bindings: list[ResourceBinding] | None = Field(default=None)
    # Off the wire when None: the release before named keys drops only a set key.
    preset_id: uuid.UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    """Preset the config was built from, whose bound provider key its runs use.
    None in payloads recorded before named keys."""
    refuse_tool_calls: str | None = Field(default=None)
    builtin_tool_recorder: str | None = Field(default=None)
    subagent_internal_tools: list[str] | None = Field(default=None)
    subagent_actions: list[str] | None = Field(default=None)
    subagent_denied_actions: list[str] | None = Field(default=None)
