"""Unit tests for deferred tool loading (ToolSearch) policy helpers."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tracecat.agent.common.types import (
    MCPHttpServerConfig,
    MCPServerConfig,
    MCPServerToolSummary,
    MCPStdioServerConfig,
    SandboxAgentConfig,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.tool_search import (
    ALWAYS_LOAD_MAX_TOOLS,
    NON_ANTHROPIC_TOOL_SEARCH_MCP_TOOL_THRESHOLD,
    count_stdio_mcp_tools,
    is_claude_model_family,
    select_always_load_actions,
    should_enable_tool_search,
)
from tracecat.agent.types import AgentConfig
from tracecat.agent.workflow_config import (
    agent_config_from_payload,
    agent_config_to_payload,
)
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.integrations.schemas import MCPToolSummary

NON_CLAUDE_PROVIDERS = [
    ("openai", "gpt-6-luna"),
    ("azure_openai", "gpt-5"),
    ("azure_ai", "DeepSeek-R1"),
    ("gemini", "gemini-2.5-pro"),
    ("vertex_ai", "gemini-2.5-pro"),
    ("mistral", "mistral-large-latest"),
    ("ollama", "llama3.3"),
    ("vllm", "qwen2.5-72b"),
    ("openrouter", "openai/gpt-5"),
    ("litellm", "openai/gpt-5"),
    ("custom-model-provider", "customer-alias"),
]

CLAUDE_ON_OTHER_PROVIDERS = [
    ("vertex_ai", "claude-sonnet-4-5@20250929"),
    ("vertex_ai", "publishers/anthropic/models/claude-opus-4-6"),
    ("openrouter", "anthropic/claude-sonnet-4-5"),
    ("litellm", "anthropic/claude-opus-4-6"),
    ("custom-model-provider", "claude-haiku-4-5"),
    ("custom-model-provider", "anthropic:claude-sonnet-4-5"),
]


class TestToolSearchPolicy:
    @pytest.mark.parametrize("mcp_tool_count", [0, 100, 101, 221])
    def test_anthropic_always_enables_tool_search(self, mcp_tool_count: int) -> None:
        assert (
            should_enable_tool_search(
                model_provider="anthropic",
                model_name="claude-sonnet-4-5",
                mcp_tool_count=mcp_tool_count,
            )
            is True
        )

    @pytest.mark.parametrize(
        "model_name",
        [
            "bedrock-profile",
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "anthropic.claude-opus-4-6-v1",
        ],
    )
    @pytest.mark.parametrize("mcp_tool_count", [0, 100, 101, 221])
    def test_bedrock_always_disables_tool_search(
        self, model_name: str, mcp_tool_count: int
    ) -> None:
        assert is_claude_model_family("bedrock", model_name) is False
        assert (
            should_enable_tool_search(
                model_provider="bedrock",
                model_name=model_name,
                mcp_tool_count=mcp_tool_count,
            )
            is False
        )

    @pytest.mark.parametrize(
        ("model_provider", "model_name"), CLAUDE_ON_OTHER_PROVIDERS
    )
    @pytest.mark.parametrize("mcp_tool_count", [0, 100, 101, 221])
    def test_claude_on_other_provider_always_enables_tool_search(
        self, model_provider: str, model_name: str, mcp_tool_count: int
    ) -> None:
        assert is_claude_model_family(model_provider, model_name) is True
        assert (
            should_enable_tool_search(
                model_provider=model_provider,
                model_name=model_name,
                mcp_tool_count=mcp_tool_count,
            )
            is True
        )

    @pytest.mark.parametrize(("model_provider", "model_name"), NON_CLAUDE_PROVIDERS)
    @pytest.mark.parametrize(
        ("mcp_tool_count", "expected"),
        [
            (0, False),
            (NON_ANTHROPIC_TOOL_SEARCH_MCP_TOOL_THRESHOLD, False),
            (NON_ANTHROPIC_TOOL_SEARCH_MCP_TOOL_THRESHOLD + 1, True),
            (221, True),
        ],
    )
    def test_non_claude_providers_gate_on_tool_count(
        self,
        model_provider: str,
        model_name: str,
        mcp_tool_count: int,
        expected: bool,
    ) -> None:
        assert is_claude_model_family(model_provider, model_name) is False
        assert (
            should_enable_tool_search(
                model_provider=model_provider,
                model_name=model_name,
                mcp_tool_count=mcp_tool_count,
            )
            is expected
        )

    def test_count_stdio_mcp_tools_counts_all_non_missing_exposed_stdio_tools(
        self,
    ) -> None:
        http_server: MCPHttpServerConfig = {
            "type": "http",
            "name": "remote",
            "url": "https://mcp.example.com/mcp",
        }
        stdio_server: MCPStdioServerConfig = {
            "type": "stdio",
            "name": "local-a",
            "command": "uvx",
            "tools": [
                {"name": "valid_one", "enabled": True, "status": "available"},
                {"name": "valid_two"},
                # Disabled tools are still returned by the stdio server's
                # tools/list and sent by the CLI when tool search is off.
                {"name": "disabled_one", "enabled": False, "status": "available"},
                {"name": "missing_one", "enabled": True, "status": "missing"},
            ],
        }
        empty_probed_stdio: MCPStdioServerConfig = {
            "type": "stdio",
            "name": "local-empty",
            "command": "uvx",
            "tools": [],
        }
        servers: list[MCPServerConfig] = [http_server, stdio_server, empty_probed_stdio]

        assert count_stdio_mcp_tools(servers) == 3
        assert count_stdio_mcp_tools(None) == 0

    def test_stdio_server_with_many_disabled_tools_keeps_tool_search_on(self) -> None:
        tools: list[MCPServerToolSummary] = [
            MCPServerToolSummary(name="enabled_tool", enabled=True, status="available"),
            *(
                MCPServerToolSummary(
                    name=f"disabled_tool_{i}", enabled=False, status="available"
                )
                for i in range(149)
            ),
        ]
        stdio_server: MCPStdioServerConfig = {
            "type": "stdio",
            "name": "large-stdio",
            "command": "uvx",
            "tools": tools,
        }

        counted = count_stdio_mcp_tools([stdio_server])
        assert counted == 150
        assert (
            should_enable_tool_search(
                model_provider="openai",
                model_name="gpt-6-luna",
                mcp_tool_count=counted,
            )
            is True
        )

    def test_preset_resolver_preserves_full_discovered_stdio_count_past_filtering(
        self,
    ) -> None:
        workspace_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        integration_id = uuid.UUID("00000000-0000-0000-0000-000000000099")
        stored_tools = [
            MCPToolSummary(name="enabled_tool", enabled=True).model_dump(),
            *[
                MCPToolSummary(name=f"disabled_tool_{i}", enabled=False).model_dump()
                for i in range(149)
            ],
            MCPToolSummary(name="missing_tool", status="missing").model_dump(),
        ]
        row = SimpleNamespace(
            id=integration_id,
            workspace_id=workspace_id,
            name="Large Stdio",
            slug="large-stdio",
            server_type="stdio",
            stdio_command="uvx",
            stdio_args=["large-mcp"],
            timeout=30,
            tools=stored_tools,
        )
        role = Role(
            type="service",
            service_id="tracecat-agent-executor",
            workspace_id=workspace_id,
            organization_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        )
        preset_service = AgentPresetService(session=cast(Any, None), role=role)

        refs = preset_service.mcp_integration_refs(
            [str(integration_id)],
            cast(Any, {integration_id: row}),
        )

        assert refs is not None
        assert len(refs) == 1
        ref = cast(MCPStdioServerConfig, refs[0])
        assert len(ref.get("tools") or []) == 1
        assert ref.get("discovered_tool_count") == 150

        # Round-trip through the Temporal workflow payload boundary and
        # SandboxAgentConfig to verify discovered_tool_count survives end to end.
        resolved_cfg = AgentConfig(
            model_provider="openai",
            model_name="gpt-6-luna",
            mcp_servers=refs,
        )
        wire_json = agent_config_to_payload(resolved_cfg).model_dump_json()
        rehydrated_cfg = agent_config_from_payload(
            AgentConfigPayload.model_validate_json(wire_json)
        )
        sandbox_cfg = SandboxAgentConfig.from_agent_config(rehydrated_cfg)

        counted = count_stdio_mcp_tools(sandbox_cfg.mcp_servers)
        assert counted == 150
        assert (
            should_enable_tool_search(
                model_provider=sandbox_cfg.model_provider,
                model_name=sandbox_cfg.model_name,
                mcp_tool_count=counted,
            )
            is True
        )

    def test_unprobed_stdio_server_returns_unknown_and_keeps_tool_search_on(
        self,
    ) -> None:
        unprobed_stdio: MCPStdioServerConfig = {
            "type": "stdio",
            "name": "local-unprobed",
            "command": "uvx",
        }

        assert count_stdio_mcp_tools([unprobed_stdio]) is None
        assert (
            should_enable_tool_search(
                model_provider="openai",
                model_name="gpt-6-luna",
                mcp_tool_count=None,
            )
            is True
        )
        assert (
            should_enable_tool_search(
                model_provider="bedrock",
                model_name="bedrock-profile",
                mcp_tool_count=None,
            )
            is False
        )
        assert select_always_load_actions(
            model_provider="openai",
            model_name="gpt-6-luna",
            mcp_tool_count=None,
            explicit_actions=["core.cases.list_cases"],
            available_tools=["core.cases.list_cases"],
        ) == ["core.cases.list_cases"]


class TestSelectAlwaysLoadActions:
    def test_empty_at_or_below_threshold(self) -> None:
        available = [f"core.action_{i}" for i in range(100)]
        assert (
            select_always_load_actions(
                model_provider="openai",
                model_name="gpt-6-luna",
                mcp_tool_count=100,
                explicit_actions=available[:10],
                available_tools=available,
            )
            == []
        )

    @pytest.mark.parametrize(
        ("model_provider", "model_name"),
        [
            ("anthropic", "claude-sonnet-4-5"),
            ("bedrock", "us.anthropic.claude-sonnet-4-5-20250929-v1:0"),
            ("vertex_ai", "claude-sonnet-4-5@20250929"),
            ("openrouter", "anthropic/claude-opus-4-6"),
        ],
    )
    def test_empty_for_claude_and_bedrock_above_threshold(
        self, model_provider: str, model_name: str
    ) -> None:
        available = [f"core.action_{i}" for i in range(150)]
        assert (
            select_always_load_actions(
                model_provider=model_provider,
                model_name=model_name,
                mcp_tool_count=150,
                explicit_actions=available[:10],
                available_tools=available,
            )
            == []
        )

    def test_selects_only_explicit_preset_actions_above_threshold(self) -> None:
        namespace_tools = [f"core.ns_tool_{i}" for i in range(120)]
        explicit_tools = [
            "core.ns_tool_5",
            "core.ns_tool_2",
            "core.ns_tool_5",  # duplicate
            "core.not_compiled",  # absent from available_tools
            "mcp__jira__get_issue",
        ]
        available = [*namespace_tools, "mcp__jira__get_issue"]

        selected = select_always_load_actions(
            model_provider="openai",
            model_name="gpt-6-luna",
            mcp_tool_count=len(available),
            explicit_actions=explicit_tools,
            available_tools=available,
        )

        assert selected == [
            "core.ns_tool_5",
            "core.ns_tool_2",
            "mcp__jira__get_issue",
        ]

    def test_empty_when_preset_has_only_namespaces(self) -> None:
        available = [f"core.ns_tool_{i}" for i in range(150)]
        assert (
            select_always_load_actions(
                model_provider="openai",
                model_name="gpt-6-luna",
                mcp_tool_count=150,
                explicit_actions=None,
                available_tools=available,
            )
            == []
        )

    def test_caps_at_always_load_max_tools(self) -> None:
        available = [f"core.tool_{i}" for i in range(150)]
        selected = select_always_load_actions(
            model_provider="openai",
            model_name="gpt-6-luna",
            mcp_tool_count=150,
            explicit_actions=available,
            available_tools=available,
        )

        assert len(selected) == ALWAYS_LOAD_MAX_TOOLS
        assert selected == available[:ALWAYS_LOAD_MAX_TOOLS]
