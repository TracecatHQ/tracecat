"""Conversions between workflow-safe agent config payloads and runtime config."""

from __future__ import annotations

from dataclasses import replace

from tracecat.agent.common.types import (
    MCPHttpServerConfig,
    MCPServerConfig,
    MCPServerToolSummary,
    MCPStdioServerConfig,
)
from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.agent.types import AgentConfig
from tracecat.agent.workflow_schemas import (
    AgentConfigPayload,
    MCPHttpServerConfigPayload,
    MCPServerConfigPayload,
    MCPServerToolSummaryPayload,
    MCPStdioServerConfigPayload,
    ResolvedSkillRefPayload,
)
from tracecat.exceptions import TracecatValidationError


def _mcp_server_to_payload(
    server: MCPServerConfig,
) -> MCPHttpServerConfigPayload | MCPStdioServerConfigPayload:
    match server:
        case {
            "type": "stdio",
            "name": str(name),
            "command": str(command),
        }:
            return MCPStdioServerConfigPayload(
                type="stdio",
                name=name,
                command=command,
                args=server.get("args"),
                env=server.get("env"),
                timeout=server.get("timeout"),
                id=server.get("id"),
                tools=(
                    [MCPServerToolSummaryPayload.model_validate(tool) for tool in tools]
                    if (tools := server.get("tools")) is not None
                    else None
                ),
            )
        case {
            "name": str(name),
            "url": str(url),
        }:
            return MCPHttpServerConfigPayload(
                type="http",
                name=name,
                url=url,
                headers=server.get("headers"),
                transport=server.get("transport"),
                timeout=server.get("timeout"),
                id=server.get("id"),
                tunnel_id=server.get("tunnel_id"),
                tools=(
                    [MCPServerToolSummaryPayload.model_validate(tool) for tool in tools]
                    if (tools := server.get("tools")) is not None
                    else None
                ),
            )
        case _:
            raise TracecatValidationError(f"Unsupported MCP server config: {server!r}")


def _mcp_server_from_payload(server: MCPServerConfigPayload) -> MCPServerConfig:
    match server:
        case MCPStdioServerConfigPayload():
            stdio_server: MCPStdioServerConfig = {
                "type": "stdio",
                "name": server.name,
                "command": server.command,
            }
            if server.args is not None:
                stdio_server["args"] = server.args
            if server.env is not None:
                stdio_server["env"] = server.env
            if server.timeout is not None:
                stdio_server["timeout"] = server.timeout
            if server.id is not None:
                stdio_server["id"] = server.id
            if server.tools is not None:
                tools: list[MCPServerToolSummary] = []
                for tool in server.tools:
                    summary: MCPServerToolSummary = {
                        "name": tool.name,
                        "enabled": tool.enabled,
                        "requires_approval": tool.requires_approval,
                        "status": tool.status,
                    }
                    if tool.description is not None:
                        summary["description"] = tool.description
                    tools.append(summary)
                stdio_server["tools"] = tools
            return stdio_server
        case MCPHttpServerConfigPayload():
            http_server: MCPHttpServerConfig = {
                "type": "http",
                "name": server.name,
                "url": server.url,
            }
            if server.headers is not None:
                http_server["headers"] = server.headers
            if server.transport is not None:
                http_server["transport"] = server.transport
            if server.timeout is not None:
                http_server["timeout"] = server.timeout
            if server.id is not None:
                http_server["id"] = server.id
            if server.tunnel_id is not None:
                http_server["tunnel_id"] = server.tunnel_id
            if server.tools is not None:
                http_tools: list[MCPServerToolSummary] = []
                for tool in server.tools:
                    http_summary: MCPServerToolSummary = {
                        "name": tool.name,
                        "enabled": tool.enabled,
                        "requires_approval": tool.requires_approval,
                        "status": tool.status,
                    }
                    if tool.description is not None:
                        http_summary["description"] = tool.description
                    http_tools.append(http_summary)
                http_server["tools"] = http_tools
            return http_server


def _resolved_skill_to_payload(skill: ResolvedSkillRef) -> ResolvedSkillRefPayload:
    """Convert a resolved skill ref into a workflow-safe payload."""

    return ResolvedSkillRefPayload(
        origin=skill.origin,
        skill_id=skill.skill_id,
        skill_name=skill.skill_name,
        skill_version_id=skill.skill_version_id,
        manifest_sha256=skill.manifest_sha256,
    )


def _resolved_skill_from_payload(skill: ResolvedSkillRefPayload) -> ResolvedSkillRef:
    """Convert a workflow-safe skill ref back into a runtime dataclass."""

    return ResolvedSkillRef(
        origin=skill.origin,
        skill_id=skill.skill_id,
        skill_name=skill.skill_name,
        skill_version_id=skill.skill_version_id,
        manifest_sha256=skill.manifest_sha256,
    )


def agent_config_to_payload(config: AgentConfig) -> AgentConfigPayload:
    """Convert runtime AgentConfig to workflow-safe payload."""
    return AgentConfigPayload(
        model_name=config.model_name,
        model_provider=config.model_provider,
        catalog_id=config.catalog_id,
        base_url=config.base_url,
        passthrough=config.passthrough,
        instructions=config.instructions,
        output_type=config.output_type,
        actions=config.actions,
        namespaces=config.namespaces,
        tool_approvals=config.tool_approvals,
        tool_tunnels=config.tool_tunnels,
        model_settings=config.model_settings,
        mcp_servers=(
            [_mcp_server_to_payload(server) for server in config.mcp_servers]
            if config.mcp_servers
            else None
        ),
        agents=config.agents,
        retries=config.retries,
        reasoning_effort=config.reasoning_effort,
        enable_internet_access=config.enable_internet_access,
        resolved_skills=(
            [_resolved_skill_to_payload(skill) for skill in config.resolved_skills]
            if config.resolved_skills
            else None
        ),
        builtin_skills=config.builtin_skills,
        resource_bindings=config.resource_bindings,
        preset_id=config.preset_id,
        refuse_tool_calls=config.refuse_tool_calls,
        builtin_tool_recorder=config.builtin_tool_recorder,
        subagent_internal_tools=config.subagent_internal_tools,
        subagent_actions=config.subagent_actions,
        subagent_denied_actions=config.subagent_denied_actions,
    )


def agent_config_from_payload(payload: AgentConfigPayload) -> AgentConfig:
    """Convert workflow-safe payload back to runtime AgentConfig."""
    return AgentConfig(
        model_name=payload.model_name,
        model_provider=payload.model_provider,
        catalog_id=payload.catalog_id,
        base_url=payload.base_url,
        passthrough=payload.passthrough,
        instructions=payload.instructions,
        output_type=payload.output_type,
        actions=payload.actions,
        namespaces=payload.namespaces,
        tool_approvals=payload.tool_approvals,
        tool_tunnels=payload.tool_tunnels,
        model_settings=payload.model_settings,
        mcp_servers=(
            [_mcp_server_from_payload(server) for server in payload.mcp_servers]
            if payload.mcp_servers
            else None
        ),
        agents=payload.agents,
        retries=payload.retries,
        reasoning_effort=payload.reasoning_effort,
        enable_internet_access=payload.enable_internet_access,
        resolved_skills=(
            [_resolved_skill_from_payload(skill) for skill in payload.resolved_skills]
            if payload.resolved_skills
            else None
        ),
        builtin_skills=payload.builtin_skills,
        resource_bindings=payload.resource_bindings,
        preset_id=payload.preset_id,
        refuse_tool_calls=payload.refuse_tool_calls,
        builtin_tool_recorder=payload.builtin_tool_recorder,
        subagent_internal_tools=payload.subagent_internal_tools,
        subagent_actions=payload.subagent_actions,
        subagent_denied_actions=payload.subagent_denied_actions,
    )


def with_root_subagent_tools(child: AgentConfig, root: AgentConfig) -> AgentConfig:
    """A subagent's config with the registry actions its root adds and withholds.

    Unchanged when the root sets neither, which is every run but one whose
    caller asked for it. Actions a namespace selection pulls in are withheld
    when the scope's tools are built.
    """
    added = root.subagent_actions or []
    denied = frozenset(root.subagent_denied_actions or ())
    if not added and not denied:
        return child
    kept = [action for action in child.actions or [] if action not in denied]
    return replace(child, actions=list(dict.fromkeys([*kept, *added])))
