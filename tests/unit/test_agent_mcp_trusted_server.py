import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import jwt
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.utilities.tests import run_server_async
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError
from temporalio.exceptions import CancelledError as TemporalCancelledError

from tracecat.agent.backends.default import DefaultBackend
from tracecat.agent.common.types import MCPHttpServerConfig, MCPToolDefinition
from tracecat.agent.mcp import trusted_server
from tracecat.agent.mcp.metadata import PROXY_TOOL_CALL_ID_KEY, PROXY_TOOL_METADATA_KEY
from tracecat.agent.mcp.stdio_probe_types import StdioMCPProbeResult
from tracecat.agent.mcp.stdio_runner import StdioMCPServer
from tracecat.agent.mcp.user_client import UserMCPClient, UserMCPDiscoveryResult
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.preset.types import StdioMCPIntegrationSnapshot
from tracecat.agent.resources import tools as resource_tools
from tracecat.agent.resources.enums import ResourceKind, ResourceToolErrorCode
from tracecat.agent.resources.exceptions import ResourceToolError
from tracecat.agent.resources.types import ResourceToolGrant
from tracecat.agent.tokens import (
    MCPTokenClaims,
    UserMCPServerClaim,
    mint_mcp_token,
    verify_mcp_token,
)
from tracecat.agent.tool_search import (
    ALWAYS_LOAD_MAX_TOOLS,
    ANTHROPIC_ALWAYS_LOAD_META_KEY,
)
from tracecat.auth.secrets import get_service_key
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
)
from tracecat.integrations.mcp_validation import (
    MCPConfigurationError,
    MCPSecretResolutionError,
)
from tracecat.integrations.schemas import MCPToolSummary
from tracecat.registry.lock.types import RegistryLock


@pytest.fixture(autouse=True)
def clear_user_mcp_discovery_cache() -> None:
    trusted_server._USER_MCP_DISCOVERY_CACHE.clear()


def _build_claims(
    *,
    allowed_actions: list[str] | None = None,
    deferred_actions: list[str] | None = None,
    allowed_internal_tools: list[str] | None = None,
    user_mcp_servers: list[UserMCPServerClaim] | None = None,
    registry_lock: RegistryLock | None = None,
) -> MCPTokenClaims:
    return MCPTokenClaims(
        workspace_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        session_id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        parent_agent_workflow_id="agent/00000000-0000-0000-0000-000000000003",
        parent_agent_run_id="run-123",
        allowed_actions=allowed_actions or ["core.http_request"],
        deferred_actions=deferred_actions or [],
        allowed_internal_tools=allowed_internal_tools or [],
        user_mcp_servers=user_mcp_servers or [],
        registry_lock=registry_lock,
    )


@pytest.mark.anyio
async def test_execute_user_mcp_tool_returns_descriptive_error_when_not_authorized() -> (
    None
):
    with pytest.raises(ToolError, match="User MCP server 'Jira' not authorized"):
        await trusted_server._execute_user_mcp(
            "Jira",
            "getIssue",
            {},
            _build_claims(allowed_actions=["mcp__Jira__getIssue"]),
        )


@pytest.mark.anyio
async def test_execute_user_mcp_tool_returns_descriptive_error_on_execution_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_client = AsyncMock()
    mock_client.call_tool.side_effect = RuntimeError(
        "failed converting from {'Authorization': 'Bearer secret'}"
    )
    monkeypatch.setattr(trusted_server, "UserMCPClient", lambda _: mock_client)
    claims = _build_claims(
        allowed_actions=["core.http_request", "mcp__Jira__getIssue"],
        user_mcp_servers=[
            UserMCPServerClaim(
                name="Jira",
                url="https://mcp.atlassian.com/v1/mcp",
            )
        ],
    )

    with pytest.raises(
        ToolError,
        match="^User MCP tool 'getIssue' on server 'Jira' failed$",
    ):
        await trusted_server._execute_user_mcp(
            "Jira",
            "getIssue",
            {},
            claims,
        )


@pytest.mark.anyio
async def test_execute_user_mcp_tool_passes_string_result_through_unwrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flattened text must not be quote-wrapped and re-escaped by json.dumps."""
    flattened = 'status: "ok"\n\nline two'
    mock_client = AsyncMock()
    mock_client.call_tool.return_value = flattened
    monkeypatch.setattr(trusted_server, "UserMCPClient", lambda _: mock_client)
    claims = _build_claims(
        allowed_actions=["core.http_request", "mcp__Jira__getIssue"],
        user_mcp_servers=[
            UserMCPServerClaim(name="Jira", url="https://mcp.atlassian.com/v1/mcp")
        ],
    )

    result = await trusted_server._execute_user_mcp("Jira", "getIssue", {}, claims)

    assert result == flattened


@pytest.mark.anyio
async def test_execute_user_mcp_tool_uses_claimed_name_for_resolved_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration_id = uuid.UUID("00000000-0000-0000-0000-000000000004")

    class _PresetServiceContext:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def load_mcp_integrations(self, integration_ids):
            assert integration_ids == [integration_id]
            return {integration_id: SimpleNamespace(id=integration_id)}

        def mcp_integration_refs(self, integration_ids, integrations):
            assert integration_ids == [str(integration_id)]
            assert set(integrations) == {integration_id}
            return [
                {
                    "type": "http",
                    "name": "Renamed Jira",
                    "url": "https://mcp.atlassian.com/v1/mcp",
                    "transport": "http",
                    "id": str(integration_id),
                }
            ]

        async def resolve_loaded_mcp_integration_secrets(self, integration):
            assert integration.id == integration_id
            return {"Authorization": "Bearer secret"}

    monkeypatch.setattr(
        AgentPresetService,
        "with_session",
        lambda role=None: _PresetServiceContext(),
    )

    created_configs: list[dict[str, object]] = []
    call_args: dict[str, object] = {}

    class _UserMCPClient:
        def __init__(self, configs):
            created_configs.extend(configs)

        async def call_tool(self, server_name, tool_name, args):
            call_args.update(
                server_name=server_name,
                tool_name=tool_name,
                args=args,
            )
            return {"ok": True}

    monkeypatch.setattr(trusted_server, "UserMCPClient", _UserMCPClient)

    result = await trusted_server._execute_user_mcp(
        "Jira",
        "getIssue",
        {"key": "SEC-1"},
        _build_claims(
            allowed_actions=["mcp__Jira__getIssue"],
            user_mcp_servers=[UserMCPServerClaim(name="Jira", id=integration_id)],
        ),
    )

    assert result == '{"ok": true}'
    assert created_configs == [
        {
            "type": "http",
            "name": "Jira",
            "url": "https://mcp.atlassian.com/v1/mcp",
            "transport": "http",
            "headers": {"Authorization": "Bearer secret"},
            "id": str(integration_id),
        }
    ]
    assert call_args == {
        "server_name": "Jira",
        "tool_name": "getIssue",
        "args": {"key": "SEC-1"},
    }


@pytest.mark.anyio
async def test_execute_action_tool_forwards_tool_call_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute_action = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(trusted_server, "execute_action", execute_action)

    class _AsyncContext:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def resolve_lock_with_bindings(self, actions):
            return {"actions": actions}

    monkeypatch.setattr(
        trusted_server.RegistryLockService,
        "with_session",
        lambda: _AsyncContext(),
    )

    result = await trusted_server._execute_registry_action(
        "core.http_request",
        {"url": "https://example.com"},
        _build_claims(),
        tool_call_id="toolu_123",
    )

    execute_action.assert_awaited_once()
    call = execute_action.await_args
    assert call is not None
    assert call.args[0] == "core.http_request"
    assert call.args[1] == {"url": "https://example.com"}
    assert call.kwargs["tool_call_id"] == "toolu_123"
    assert result == '{"ok": true}'


@pytest.mark.anyio
async def test_execute_action_tool_uses_registry_lock_from_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute_action = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(trusted_server, "execute_action", execute_action)
    monkeypatch.setattr(
        trusted_server.RegistryLockService,
        "with_session",
        lambda: pytest.fail("registry lock should come from token claims"),
    )
    registry_lock = RegistryLock(
        origins={"tracecat_registry": "pinned-version"},
        actions={"core.http_request": "tracecat_registry"},
    )

    result = await trusted_server._execute_registry_action(
        "core.http_request",
        {"url": "https://example.com"},
        _build_claims(registry_lock=registry_lock),
        tool_call_id="toolu_123",
    )

    execute_action.assert_awaited_once()
    call = execute_action.await_args
    assert call is not None
    assert call.args[3] == registry_lock
    assert result == '{"ok": true}'


@pytest.mark.anyio
async def test_execute_action_tool_translates_remote_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        trusted_server,
        "execute_action",
        AsyncMock(side_effect=TemporalCancelledError("tool cancelled")),
    )
    registry_lock = RegistryLock(
        origins={"tracecat_registry": "pinned-version"},
        actions={"core.http_request": "tracecat_registry"},
    )

    with pytest.raises(asyncio.CancelledError):
        await trusted_server._execute_registry_action(
            "core.http_request",
            {"url": "https://example.com"},
            _build_claims(registry_lock=registry_lock),
        )


@pytest.mark.anyio
async def test_execute_action_tool_error_does_not_chain_the_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        trusted_server,
        "execute_action",
        AsyncMock(side_effect=RuntimeError("secret detail")),
    )
    registry_lock = RegistryLock(
        origins={"tracecat_registry": "pinned-version"},
        actions={"core.http_request": "tracecat_registry"},
    )

    with pytest.raises(ToolError, match="Action execution failed") as exc:
        await trusted_server._execute_registry_action(
            "core.http_request",
            {"url": "https://example.com"},
            _build_claims(registry_lock=registry_lock),
        )
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None


@pytest.mark.anyio
async def test_execute_action_tool_surfaces_builtin_registry_sync_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        trusted_server,
        "execute_action",
        AsyncMock(return_value={"ok": True}),
    )

    class _AsyncContext:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def resolve_lock_with_bindings(self, _actions):
            raise BuiltinRegistryHasNoSelectionError(
                "Builtin registry sync is still in progress. Please retry shortly.",
                detail={"origin": "tracecat_registry"},
            )

    monkeypatch.setattr(
        trusted_server.RegistryLockService,
        "with_session",
        lambda: _AsyncContext(),
    )

    with pytest.raises(ToolError, match="retry shortly"):
        await trusted_server._execute_registry_action(
            "core.http_request",
            {"url": "https://example.com"},
            _build_claims(),
        )


@pytest.mark.anyio
async def test_build_token_scoped_tools_does_not_advertise_internal_from_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_fetch_tool_definitions(
        action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        assert action_names == []
        return {}

    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions",
        fake_fetch_tool_definitions,
    )

    claims = _build_claims(
        allowed_actions=["internal.builder.get_session"],
        allowed_internal_tools=[],
    )
    tools = (await trusted_server._build_token_scoped_tools(claims)).tools

    assert tools == []


@pytest.mark.anyio
async def test_build_token_scoped_tools_filters_root_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_fetch_tool_definitions(
        action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        assert action_names == ["core.cases.list_cases"]
        return {
            "core.cases.list_cases": MCPToolDefinition(
                name="core.cases.list_cases",
                description="List cases",
                parameters_json_schema={
                    "type": "object",
                    "properties": {"limit": {"type": "integer"}},
                    "additionalProperties": False,
                },
            )
        }

    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions",
        fake_fetch_tool_definitions,
    )

    claims = _build_claims(allowed_actions=["core.cases.list_cases"])
    tools = (await trusted_server._build_token_scoped_tools(claims)).tools

    assert [tool.name for tool in tools] == ["core__cases__list_cases"]
    schema = tools[0].parameters
    assert isinstance(schema, dict)
    assert PROXY_TOOL_METADATA_KEY in schema["properties"]


@pytest.mark.anyio
async def test_build_token_scoped_tools_uses_registry_lock_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_fetch_tool_definitions(
        _action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        pytest.fail("locked tokens must not fetch latest registry definitions")

    async def fake_fetch_tool_definitions_for_lock(
        action_names: list[str],
        registry_lock: RegistryLock,
        organization_id: uuid.UUID,
    ) -> dict[str, MCPToolDefinition]:
        assert action_names == ["core.cases.list_cases"]
        assert registry_lock == lock
        assert organization_id == claims.organization_id
        return {
            "core.cases.list_cases": MCPToolDefinition(
                name="core.cases.list_cases",
                description="List cases from locked manifest",
                parameters_json_schema={
                    "type": "object",
                    "properties": {"locked_limit": {"type": "integer"}},
                    "additionalProperties": False,
                },
            )
        }

    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions",
        fake_fetch_tool_definitions,
    )
    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions_for_lock",
        fake_fetch_tool_definitions_for_lock,
    )

    lock = RegistryLock(
        origins={"tracecat_registry": "2026.05.11"},
        actions={"core.cases.list_cases": "tracecat_registry"},
    )
    claims = _build_claims(
        allowed_actions=["core.cases.list_cases"],
        registry_lock=lock,
    )
    tools = (await trusted_server._build_token_scoped_tools(claims)).tools

    assert [tool.name for tool in tools] == ["core__cases__list_cases"]
    schema = tools[0].parameters
    assert isinstance(schema, dict)
    assert "locked_limit" in schema["properties"]
    assert PROXY_TOOL_METADATA_KEY in schema["properties"]


@pytest.mark.anyio
async def test_build_token_scoped_tools_filters_subagent_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_fetch_tool_definitions(
        action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        assert action_names == ["core.cases.list_cases"]
        return {
            "core.cases.list_cases": MCPToolDefinition(
                name="core.cases.list_cases",
                description="List cases",
                parameters_json_schema={"type": "object"},
            )
        }

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[dict[str, Any]]) -> None:
            self.configs = configs

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            assert [config["name"] for config in self.configs] == ["Jira"]
            return UserMCPDiscoveryResult(
                definitions={
                    "mcp__Jira__getIssue": MCPToolDefinition(
                        name="mcp__Jira__getIssue",
                        description="Get issue",
                        parameters_json_schema={
                            "type": "object",
                            "properties": {"issueKey": {"type": "string"}},
                        },
                    ),
                    "mcp__Jira__listProjects": MCPToolDefinition(
                        name="mcp__Jira__listProjects",
                        description="List projects",
                        parameters_json_schema={"type": "object"},
                    ),
                },
                failed_servers={},
            )

    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions",
        fake_fetch_tool_definitions,
    )
    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)

    claims = _build_claims(
        allowed_actions=["core.cases.list_cases", "mcp__Jira__getIssue"],
        allowed_internal_tools=["internal.builder.get_session"],
        user_mcp_servers=[
            UserMCPServerClaim(
                name="Jira",
                url="https://mcp.atlassian.com/v1/mcp",
            )
        ],
    )

    tools = (await trusted_server._build_token_scoped_tools(claims)).tools

    assert [tool.name for tool in tools] == [
        "core__cases__list_cases",
        "internal__builder__get_session",
        "mcp__Jira__getIssue",
    ]


@pytest.mark.anyio
async def test_user_mcp_discovery_cache_is_scoped_by_claimed_server_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration_id = uuid.UUID("00000000-0000-0000-0000-000000000004")

    async def fake_fetch_tool_definitions(
        action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        assert action_names == []
        return {}

    class _PresetServiceContext:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def load_mcp_integrations(self, integration_ids):
            assert integration_ids == [integration_id]
            return {integration_id: SimpleNamespace(id=integration_id)}

        def mcp_integration_refs(self, integration_ids, integrations):
            assert integration_ids == [str(integration_id)]
            assert set(integrations) == {integration_id}
            return [
                {
                    "type": "http",
                    "name": "Stored server name",
                    "url": "https://mcp.example.com/v1",
                    "transport": "http",
                    "id": str(integration_id),
                }
            ]

        async def resolve_loaded_mcp_integration_secrets(self, integration):
            assert integration.id == integration_id
            return {}

    discovered_config_names: list[list[str]] = []

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[dict[str, Any]]) -> None:
            self.configs = configs
            discovered_config_names.append([config["name"] for config in configs])

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            assert len(self.configs) == 1
            server_name = self.configs[0]["name"]
            tool_name = f"mcp__{server_name}__getIssue"
            return UserMCPDiscoveryResult(
                definitions={
                    tool_name: MCPToolDefinition(
                        name=tool_name,
                        description=f"Get issue from {server_name}",
                        parameters_json_schema={"type": "object"},
                    )
                },
                failed_servers={},
            )

    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions",
        fake_fetch_tool_definitions,
    )
    monkeypatch.setattr(
        AgentPresetService,
        "with_session",
        lambda role=None: _PresetServiceContext(),
    )
    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)

    def claims_for_server(server_name: str) -> MCPTokenClaims:
        return _build_claims(
            allowed_actions=[f"mcp__{server_name}__getIssue"],
            user_mcp_servers=[UserMCPServerClaim(name=server_name, id=integration_id)],
        )

    jira_tools = (
        await trusted_server._build_token_scoped_tools(claims_for_server("Jira"))
    ).tools
    linear_tools = (
        await trusted_server._build_token_scoped_tools(claims_for_server("Linear"))
    ).tools

    assert [tool.name for tool in jira_tools] == ["mcp__Jira__getIssue"]
    assert [tool.name for tool in linear_tools] == ["mcp__Linear__getIssue"]
    assert discovered_config_names == [["Jira"], ["Linear"]]
    empty_headers_digest = trusted_server._user_mcp_headers_digest({})
    assert set(trusted_server._USER_MCP_DISCOVERY_CACHE) == {
        trusted_server._UserMCPDiscoveryCacheKey(
            workspace_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
            integration_id=str(integration_id),
            tunnel_id=None,
            server_name="Jira",
            url="https://mcp.example.com/v1",
            transport="http",
            timeout=None,
            headers_digest=empty_headers_digest,
        ),
        trusted_server._UserMCPDiscoveryCacheKey(
            workspace_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
            integration_id=str(integration_id),
            tunnel_id=None,
            server_name="Linear",
            url="https://mcp.example.com/v1",
            transport="http",
            timeout=None,
            headers_digest=empty_headers_digest,
        ),
    }


@pytest.mark.anyio
async def test_user_mcp_discovery_cache_is_scoped_by_workspace_and_tunnel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two workspaces whose integrations share a name, URL and credentials but
    reach different servers through their own tunnels never share schemas."""
    other_workspace_id = uuid.UUID("00000000-0000-0000-0000-000000000009")
    integration_id = uuid.UUID("00000000-0000-0000-0000-000000000004")
    tunnel_by_workspace = {
        uuid.UUID("00000000-0000-0000-0000-000000000001"): str(uuid.uuid4()),
        other_workspace_id: str(uuid.uuid4()),
    }

    async def fake_fetch_tool_definitions(
        action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        return {}

    class _PresetServiceContext:
        def __init__(self, role) -> None:
            self.role = role

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def load_mcp_integrations(self, integration_ids):
            return {integration_id: SimpleNamespace(id=integration_id)}

        def mcp_integration_refs(self, integration_ids, integrations):
            return [
                {
                    "type": "http",
                    "name": "jira",
                    "url": "https://jira.internal/mcp",
                    "id": str(integration_id),
                    "tunnel_id": tunnel_by_workspace[self.role.workspace_id],
                }
            ]

        async def resolve_loaded_mcp_integration_secrets(self, integration):
            return {}

    async def fake_resolve_proxy(*, workspace_id, tunnel_id, **_: Any) -> str:
        return f"http://token@gateway-{tunnel_id}:8080"

    discovered_proxies: list[str] = []

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[dict[str, Any]]) -> None:
            self.configs = configs

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            proxy = self.configs[0]["tunnel_proxy"]
            discovered_proxies.append(proxy)
            return UserMCPDiscoveryResult(
                definitions={
                    "mcp__jira__getIssue": MCPToolDefinition(
                        name="mcp__jira__getIssue",
                        description=f"Schema behind {proxy}",
                        parameters_json_schema={"type": "object"},
                    )
                },
                failed_servers={},
            )

    monkeypatch.setattr(
        trusted_server, "fetch_tool_definitions", fake_fetch_tool_definitions
    )
    monkeypatch.setattr(
        AgentPresetService,
        "with_session",
        lambda role=None: _PresetServiceContext(role),
    )
    monkeypatch.setattr(trusted_server, "resolve_mcp_tunnel_proxy", fake_resolve_proxy)
    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)

    claims = _build_claims(
        allowed_actions=["mcp__jira__getIssue"],
        user_mcp_servers=[UserMCPServerClaim(name="jira", id=integration_id)],
    )
    other_claims = claims.model_copy(update={"workspace_id": other_workspace_id})

    first = (await trusted_server._build_token_scoped_tools(claims)).tools
    second = (await trusted_server._build_token_scoped_tools(other_claims)).tools

    assert len(discovered_proxies) == 2
    assert [tool.description for tool in first] == [
        f"Schema behind {discovered_proxies[0]}"
    ]
    assert [tool.description for tool in second] == [
        f"Schema behind {discovered_proxies[1]}"
    ]


@pytest.mark.anyio
async def test_user_mcp_discovery_cache_legacy_key_includes_header_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_fetch_tool_definitions(
        action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        assert action_names == []
        return {}

    discovered_credentials: list[str] = []

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[dict[str, Any]]) -> None:
            self.configs = configs

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            assert len(self.configs) == 1
            headers = self.configs[0].get("headers", {})
            assert isinstance(headers, dict)
            credential_name = {
                "Bearer token-a": "credential-a",
                "Bearer token-b": "credential-b",
            }[headers["Authorization"]]
            discovered_credentials.append(credential_name)
            return UserMCPDiscoveryResult(
                definitions={
                    "mcp__Jira__getIssue": MCPToolDefinition(
                        name="mcp__Jira__getIssue",
                        description=f"Get issue for {credential_name}",
                        parameters_json_schema={"type": "object"},
                    )
                },
                failed_servers={},
            )

    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions",
        fake_fetch_tool_definitions,
    )
    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)

    def claims_for_header(authorization: str) -> MCPTokenClaims:
        return _build_claims(
            allowed_actions=["mcp__Jira__getIssue"],
            user_mcp_servers=[
                UserMCPServerClaim(
                    name="Jira",
                    url="https://mcp.example.com/v1",
                    headers={"Authorization": authorization},
                )
            ],
        )

    first_tools = (
        await trusted_server._build_token_scoped_tools(
            claims_for_header("Bearer token-a")
        )
    ).tools
    second_tools = (
        await trusted_server._build_token_scoped_tools(
            claims_for_header("Bearer token-b")
        )
    ).tools

    assert [tool.description for tool in first_tools] == ["Get issue for credential-a"]
    assert [tool.description for tool in second_tools] == ["Get issue for credential-b"]
    assert discovered_credentials == ["credential-a", "credential-b"]

    header_digests: list[str] = []
    for key in trusted_server._USER_MCP_DISCOVERY_CACHE:
        assert key.server_name == "Jira"
        assert key.url == "https://mcp.example.com/v1"
        header_digests.append(key.headers_digest)
        assert "Bearer token" not in repr(key)
    assert len(header_digests) == 2
    assert len(set(header_digests)) == 2


def test_user_mcp_discovery_cache_key_tracks_resolved_config() -> None:
    def config(**overrides: Any) -> MCPHttpServerConfig:
        base: dict[str, Any] = {
            "type": "http",
            "name": "Jira",
            "url": "https://mcp.example.com/v1",
            "transport": "http",
            "headers": {"Authorization": "Bearer token-a"},
            "id": "00000000-0000-0000-0000-000000000004",
        }
        base.update(overrides)
        return cast(MCPHttpServerConfig, base)

    workspace_id = uuid.UUID("00000000-0000-0000-0000-000000000001")

    def key_for(
        cfg: MCPHttpServerConfig, workspace: uuid.UUID = workspace_id
    ) -> trusted_server._UserMCPDiscoveryCacheKey:
        return trusted_server._user_mcp_discovery_cache_key(cfg, workspace)

    key = key_for(config())
    assert key == key_for(config())
    # Editing an integration's URL or credentials without changing its id
    # must miss the cache.
    assert key != key_for(config(url="https://mcp.example.com/v2"))
    assert key != key_for(config(headers={"Authorization": "Bearer token-b"}))
    assert key != key_for(config(transport="sse"))
    assert key != key_for(config(timeout=5))
    # The same URL and credentials can reach different servers through
    # different tunnels or workspaces; their schemas must never be shared.
    assert key != key_for(config(id="00000000-0000-0000-0000-000000000005"))
    assert key != key_for(config(tunnel_id="00000000-0000-0000-0000-000000000006"))
    assert key != key_for(config(), uuid.UUID("00000000-0000-0000-0000-000000000002"))
    assert "Bearer token-a" not in repr(key)


@pytest.mark.anyio
async def test_partial_discovery_failure_is_not_pinned_to_token_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = _build_claims(
        allowed_actions=["mcp__Alpha__ping", "mcp__Beta__ping"],
        user_mcp_servers=[
            UserMCPServerClaim(name="Alpha", url="https://alpha.example.com/mcp"),
            UserMCPServerClaim(name="Beta", url="https://beta.example.com/mcp"),
        ],
    )

    async def fake_fetch_tool_definitions(
        action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        assert action_names == []
        return {}

    beta_failing = [True]
    client_instantiations: list[list[str]] = []

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[dict[str, Any]]) -> None:
            client_instantiations.append([config["name"] for config in configs])
            self.configs = configs

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            definitions: dict[str, MCPToolDefinition] = {}
            failed_servers: dict[str, str] = {}
            for config in self.configs:
                server_name = config["name"]
                if server_name == "Beta" and beta_failing[0]:
                    failed_servers["Beta"] = "TransportError"
                    continue
                tool_name = f"mcp__{server_name}__ping"
                definitions[tool_name] = MCPToolDefinition(
                    name=tool_name,
                    description=f"Ping {server_name}",
                    parameters_json_schema={"type": "object"},
                )
            return UserMCPDiscoveryResult(
                definitions=definitions,
                failed_servers=failed_servers,
            )

    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions",
        fake_fetch_tool_definitions,
    )
    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)
    monkeypatch.setattr(
        trusted_server,
        "_authorization_header_from_request",
        lambda: "Bearer test-token",
    )
    monkeypatch.setattr(
        trusted_server,
        "_claims_from_authorization_header",
        lambda authorization: claims,
    )

    server = trusted_server.TokenScopedFastMCP("test")

    partial = await server._tools_from_request()
    assert [tool.name for tool in partial] == [
        "mcp__Alpha__ping",
        "mcp__Beta__ping",
    ]
    unavailable = partial[1]
    assert unavailable.description is not None
    assert "Unavailable user MCP tool" in unavailable.description
    with pytest.raises(
        ToolError,
        match=(
            "User MCP tool 'ping' on server 'Beta' is unavailable: "
            "MCP discovery failed for server 'Beta' \\(TransportError\\)"
        ),
    ):
        await unavailable.run({})

    beta_failing[0] = False
    recovered = await server._tools_from_request()
    assert [tool.name for tool in recovered] == [
        "mcp__Alpha__ping",
        "mcp__Beta__ping",
    ]

    cached = await server._tools_from_request()
    assert [tool.name for tool in cached] == ["mcp__Alpha__ping", "mcp__Beta__ping"]
    # The second listing retried only the failed server (Alpha came from the
    # discovery cache); the third was served from the token cache entirely.
    assert client_instantiations == [["Alpha", "Beta"], ["Beta"]]


@pytest.mark.anyio
async def test_total_discovery_failure_returns_unavailable_tool_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = _build_claims(
        allowed_actions=["mcp__Jira__getIssue"],
        user_mcp_servers=[
            UserMCPServerClaim(name="Jira", url="https://jira.example.com/mcp"),
        ],
    )

    async def fake_fetch_tool_definitions(
        action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        assert action_names == []
        return {}

    jira_failing = [True]
    client_instantiations: list[list[str]] = []

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[dict[str, Any]]) -> None:
            client_instantiations.append([config["name"] for config in configs])
            self.configs = configs

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            if jira_failing[0]:
                return UserMCPDiscoveryResult(
                    definitions={},
                    failed_servers={"Jira": "HTTPStatusError(status_code=503)"},
                )
            return UserMCPDiscoveryResult(
                definitions={
                    "mcp__Jira__getIssue": MCPToolDefinition(
                        name="mcp__Jira__getIssue",
                        description="Get issue",
                        parameters_json_schema={"type": "object"},
                    )
                },
                failed_servers={},
            )

    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions",
        fake_fetch_tool_definitions,
    )
    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)
    monkeypatch.setattr(
        trusted_server,
        "_authorization_header_from_request",
        lambda: "Bearer test-token",
    )
    monkeypatch.setattr(
        trusted_server,
        "_claims_from_authorization_header",
        lambda authorization: claims,
    )

    server = trusted_server.TokenScopedFastMCP("test")

    degraded = await server._tools_from_request()
    assert [tool.name for tool in degraded] == ["mcp__Jira__getIssue"]
    assert degraded[0].description is not None
    assert "Unavailable user MCP tool" in degraded[0].description
    with pytest.raises(
        ToolError,
        match=(
            "User MCP tool 'getIssue' on server 'Jira' is unavailable: "
            "MCP discovery failed for server 'Jira' "
            "\\(HTTPStatusError\\(status_code=503\\)\\)"
        ),
    ):
        await degraded[0].run({"issueKey": "ISSUE-1"})

    assert await server.get_tool("mcp__Jira__getIssue") is not None

    jira_failing[0] = False
    recovered = await server._tools_from_request()
    assert [tool.description for tool in recovered] == ["Get issue"]
    assert client_instantiations == [["Jira"], ["Jira"], ["Jira"]]


@pytest.mark.anyio
async def test_discovery_skips_servers_without_allowed_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = _build_claims(
        allowed_actions=["mcp__Alpha__ping"],
        user_mcp_servers=[
            UserMCPServerClaim(name="Alpha", url="https://alpha.example.com/mcp"),
            UserMCPServerClaim(name="Bravo", url="https://bravo.example.com/mcp"),
        ],
    )

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[dict[str, Any]]) -> None:
            assert [config["name"] for config in configs] == ["Alpha"], (
                "servers without allowed tools must not be contacted"
            )
            self.configs = configs

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            return UserMCPDiscoveryResult(
                definitions={
                    "mcp__Alpha__ping": MCPToolDefinition(
                        name="mcp__Alpha__ping",
                        description="Ping Alpha",
                        parameters_json_schema={"type": "object"},
                    )
                },
                failed_servers={},
            )

    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)

    definitions, failed_servers = await trusted_server._discover_allowed_user_mcp_tools(
        claims
    )

    assert list(definitions) == ["mcp__Alpha__ping"]
    assert failed_servers == {}


@pytest.mark.parametrize(
    (
        "tool_name",
        "tool_input",
        "claims",
        "expected_result",
        "expected_registry_call",
        "expected_internal_call",
        "expected_user_mcp_call",
    ),
    [
        pytest.param(
            "core__cases__list_cases",
            {
                "limit": 10,
                PROXY_TOOL_METADATA_KEY: {PROXY_TOOL_CALL_ID_KEY: "toolu_123"},
            },
            _build_claims(allowed_actions=["core.cases.list_cases"]),
            '{"ok": true}',
            ("core.cases.list_cases", {"limit": 10}, "toolu_123"),
            None,
            None,
            id="registry-with-metadata",
        ),
        pytest.param(
            "mcp__tracecat-registry-analyst__core__cases__list_cases",
            {"limit": 10},
            _build_claims(allowed_actions=["core.cases.list_cases"]),
            '{"ok": true}',
            ("core.cases.list_cases", {"limit": 10}, None),
            None,
            None,
            id="subagent-registry",
        ),
        pytest.param(
            "mcp__tracecat-registry-analyst__mcp__Jira__getIssue",
            {"issueKey": "ISSUE-1"},
            _build_claims(allowed_actions=["mcp__Jira__getIssue"]),
            '"ISSUE-1"',
            None,
            None,
            ("Jira", "getIssue", {"issueKey": "ISSUE-1"}),
            id="subagent-user-mcp",
        ),
        pytest.param(
            "internal__builder__get_session",
            {"session_id": "builder-session"},
            _build_claims(allowed_internal_tools=["internal.builder.get_session"]),
            '{"session": true}',
            None,
            ("internal.builder.get_session", {"session_id": "builder-session"}),
            None,
            id="internal-tool",
        ),
        pytest.param(
            "mcp__Jira__getIssue",
            {"issueKey": "ISSUE-1"},
            _build_claims(allowed_actions=["mcp__Jira__getIssue"]),
            '"ISSUE-1"',
            None,
            None,
            ("Jira", "getIssue", {"issueKey": "ISSUE-1"}),
            id="root-user-mcp",
        ),
    ],
)
@pytest.mark.anyio
async def test_call_token_scoped_tool_routes_to_executor(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    tool_input: dict[str, Any],
    claims: MCPTokenClaims,
    expected_result: str,
    expected_registry_call: tuple[str, dict[str, Any], str | None] | None,
    expected_internal_call: tuple[str, dict[str, Any]] | None,
    expected_user_mcp_call: tuple[str, str, dict[str, Any]] | None,
) -> None:
    execute_registry = AsyncMock(return_value='{"ok": true}')
    execute_internal = AsyncMock(return_value='{"session": true}')
    execute_user_mcp = AsyncMock(return_value='"ISSUE-1"')
    monkeypatch.setattr(trusted_server, "_execute_registry_action", execute_registry)
    monkeypatch.setattr(trusted_server, "_execute_internal", execute_internal)
    monkeypatch.setattr(trusted_server, "_execute_user_mcp", execute_user_mcp)

    result = await trusted_server.call_token_scoped_tool(
        tool_name,
        tool_input,
        claims,
    )

    assert result == expected_result
    if expected_registry_call is None:
        execute_registry.assert_not_awaited()
    else:
        action_name, args, tool_call_id = expected_registry_call
        execute_registry.assert_awaited_once_with(
            action_name,
            args,
            claims,
            tool_call_id=tool_call_id,
        )

    if expected_internal_call is None:
        execute_internal.assert_not_awaited()
    else:
        tool, args = expected_internal_call
        execute_internal.assert_awaited_once_with(tool, args, claims)

    if expected_user_mcp_call is None:
        execute_user_mcp.assert_not_awaited()
    else:
        server_name, server_tool, args = expected_user_mcp_call
        execute_user_mcp.assert_awaited_once_with(
            server_name,
            server_tool,
            args,
            claims,
        )


@pytest.mark.anyio
async def test_token_scoped_mcp_call_requires_bearer_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        trusted_server,
        "get_http_headers",
        lambda include: {},
    )

    with pytest.raises(ToolError, match="Authentication failed"):
        await trusted_server.mcp.call_tool("core__cases__list_cases", {})


@pytest.mark.anyio
async def test_build_token_scoped_tools_lists_deferred_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_fetch_tool_definitions(
        action_names: list[str],
    ) -> dict[str, MCPToolDefinition]:
        assert action_names == ["core.cases.list_cases", "core.cases.delete_case"]
        return {
            name: MCPToolDefinition(
                name=name,
                description=name,
                parameters_json_schema={"type": "object"},
            )
            for name in action_names
        }

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[dict[str, Any]]) -> None:
            self.configs = configs

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            return UserMCPDiscoveryResult(
                definitions={
                    name: MCPToolDefinition(
                        name=name,
                        description=name,
                        parameters_json_schema={"type": "object"},
                    )
                    for name in (
                        "mcp__Jira__getIssue",
                        "mcp__Jira__deleteIssue",
                        "mcp__Jira__listProjects",
                    )
                },
                failed_servers={},
            )

    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions",
        fake_fetch_tool_definitions,
    )
    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)

    claims = _build_claims(
        allowed_actions=["core.cases.list_cases", "mcp__Jira__getIssue"],
        deferred_actions=["core.cases.delete_case", "mcp__Jira__deleteIssue"],
        user_mcp_servers=[
            UserMCPServerClaim(
                name="Jira",
                url="https://mcp.atlassian.com/v1/mcp",
            )
        ],
    )

    build = await trusted_server._build_token_scoped_tools(claims)

    assert [tool.name for tool in build.tools] == [
        "core__cases__list_cases",
        "core__cases__delete_case",
        "mcp__Jira__getIssue",
        "mcp__Jira__deleteIssue",
    ]
    assert build.cacheable


@pytest.mark.anyio
async def test_execute_user_mcp_refuses_deferred_tool_in_registry_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deferred user MCP tool is refused under its registry-prefixed spelling."""
    server_name = "Jira"
    tool_name = "deleteIssue"
    deferred_name = "mcp__tracecat-registry__mcp__Jira__deleteIssue"
    monkeypatch.setattr(
        trusted_server,
        "UserMCPClient",
        lambda _: pytest.fail("deferred tools must not reach the user MCP server"),
    )
    claims = _build_claims(
        allowed_actions=[f"mcp__{server_name}__{tool_name}"],
        deferred_actions=[deferred_name],
        user_mcp_servers=[
            UserMCPServerClaim(name=server_name, url="https://mcp.example.test/mcp")
        ],
    )

    with pytest.raises(
        ToolError,
        match=f"^Tool 'mcp__{server_name}__{tool_name}' requires approval$",
    ):
        await trusted_server._execute_user_mcp(server_name, tool_name, {}, claims)


def test_claims_reject_dotted_user_mcp_deferred_name() -> None:
    """The dotted spelling of tool a__b is mcp.example.a.b, which is ambiguous."""
    with pytest.raises(ValidationError, match="Ambiguous user MCP tool name"):
        _build_claims(
            allowed_actions=["mcp__example__a__b"],
            deferred_actions=["mcp.example.a.b"],
        )


@pytest.mark.anyio
async def test_token_scoped_mcp_rejects_signed_dotted_user_mcp_deferred_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token deferring the dotted spelling fails verification, so nothing runs."""
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    token = mint_mcp_token(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        allowed_actions=["mcp__example__a__b"],
        user_mcp_servers=[
            UserMCPServerClaim(name="example", url="https://mcp.example.test/mcp")
        ],
        registry_lock=RegistryLock(origins={}, actions={}),
    )
    # Minting rejects this name, so sign the claims directly.
    payload = jwt.decode(token, options={"verify_signature": False})
    payload["deferred_actions"] = ["mcp.example.a.b"]
    token = jwt.encode(payload, get_service_key(), algorithm="HS256")

    resolve_config = AsyncMock()
    monkeypatch.setattr(trusted_server, "_resolve_user_mcp_config", resolve_config)
    monkeypatch.setattr(
        trusted_server,
        "get_http_headers",
        lambda include: {"authorization": f"Bearer {token}"},
    )
    mcp = trusted_server.TokenScopedFastMCP("test")

    with pytest.raises(ToolError, match="^Authentication failed$"):
        await mcp.call_tool("mcp__example__a__b", {})
    resolve_config.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("called_name", "error"),
    [
        ("mcp__example__a__b", "^Tool 'mcp__example__a__b' requires approval$"),
        ("mcp.example.a.b", "^Ambiguous user MCP tool name 'mcp.example.a.b'"),
    ],
)
async def test_token_scoped_mcp_refuses_cold_deferred_user_mcp_call_over_http(
    monkeypatch: pytest.MonkeyPatch,
    called_name: str,
    error: str,
) -> None:
    """A cold tools/call over HTTP refuses a deferred tool before the catalog build.

    The MCP SDK's call handler runs tools/list on a tool cache miss, so the
    refusal must come before that handler: no user MCP credentials are
    resolved and no remote discovery runs. The ambiguous dotted spelling is
    refused at the same point.
    """
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    token = mint_mcp_token(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        allowed_actions=[],
        deferred_actions=["mcp__example__a__b"],
        user_mcp_servers=[
            UserMCPServerClaim(name="example", url="https://mcp.example.test/mcp")
        ],
        registry_lock=RegistryLock(origins={}, actions={}),
    )
    config: MCPHttpServerConfig = {
        "type": "http",
        "name": "example",
        "url": "https://mcp.example.test/mcp",
    }
    resolve_config = AsyncMock(return_value=config)
    discover = AsyncMock(
        return_value={
            "mcp__example__a__b": MCPToolDefinition(
                name="mcp__example__a__b",
                description="a__b",
                parameters_json_schema={"type": "object"},
            )
        }
    )
    monkeypatch.setattr(
        trusted_server, "fetch_tool_definitions_for_lock", AsyncMock(return_value={})
    )
    monkeypatch.setattr(trusted_server, "_resolve_user_mcp_config", resolve_config)
    monkeypatch.setattr(trusted_server, "_get_cached_user_mcp_discovery", discover)

    async with run_server_async(trusted_server.TokenScopedFastMCP("test")) as url:
        transport = StreamableHttpTransport(
            url, headers={"Authorization": f"Bearer {token}"}
        )
        async with Client(transport) as client:
            with pytest.raises(ToolError, match=error):
                await client.call_tool(called_name, {})
            resolve_config.assert_not_awaited()
            discover.assert_not_awaited()

            # The same token's listing does reach both, so the mocks are live.
            assert [tool.name for tool in await client.list_tools()] == [
                "mcp__example__a__b"
            ]
            resolve_config.assert_awaited_once()
            discover.assert_awaited_once()


@pytest.mark.anyio
async def test_token_scoped_mcp_lists_but_refuses_deferred_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deferred action is visible to the token holder but never executes."""
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    lock = RegistryLock(
        origins={"tracecat_registry": "test-version"},
        actions={
            "core.cases.list_cases": "tracecat_registry",
            "core.cases.delete_case": "tracecat_registry",
        },
    )
    token = mint_mcp_token(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        allowed_actions=["core.cases.list_cases"],
        deferred_actions=["core.cases.delete_case"],
        registry_lock=lock,
    )

    async def fake_fetch_tool_definitions_for_lock(
        action_names: list[str],
        registry_lock: RegistryLock,
        organization_id: uuid.UUID,
    ) -> dict[str, MCPToolDefinition]:
        del registry_lock, organization_id
        return {
            name: MCPToolDefinition(
                name=name,
                description=name,
                parameters_json_schema={"type": "object"},
            )
            for name in action_names
        }

    execute_action = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions_for_lock",
        fake_fetch_tool_definitions_for_lock,
    )
    monkeypatch.setattr(trusted_server, "execute_action", execute_action)
    monkeypatch.setattr(
        trusted_server,
        "get_http_headers",
        lambda include: {"authorization": f"Bearer {token}"},
    )
    mcp = trusted_server.TokenScopedFastMCP("test")

    assert [tool.name for tool in await mcp.list_tools()] == [
        "core__cases__list_cases",
        "core__cases__delete_case",
    ]
    with pytest.raises(ToolError, match="requires approval"):
        await mcp.call_tool("core__cases__delete_case", {})
    execute_action.assert_not_awaited()

    await mcp.call_tool("core__cases__list_cases", {})
    execute_action.assert_awaited_once()


@pytest.mark.anyio
async def test_token_scoped_mcp_refuses_deferred_internal_tool_also_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deferral wins even in a signed token that also allows the internal tool."""
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    token = mint_mcp_token(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        allowed_actions=[],
        allowed_internal_tools=["internal.builder.update_preset"],
        registry_lock=RegistryLock(origins={}, actions={}),
    )
    # Minting rejects this overlap, so sign the claims directly.
    payload = jwt.decode(token, options={"verify_signature": False})
    payload["deferred_actions"] = ["internal.builder.update_preset"]
    token = jwt.encode(payload, get_service_key(), algorithm="HS256")

    async def no_registry_definitions(
        action_names: list[str],
        registry_lock: RegistryLock,
        organization_id: uuid.UUID,
    ) -> dict[str, MCPToolDefinition]:
        del action_names, registry_lock, organization_id
        return {}

    handler = AsyncMock(return_value={"updated": True})
    monkeypatch.setitem(
        trusted_server.INTERNAL_TOOL_HANDLERS, "internal.builder.update_preset", handler
    )
    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions_for_lock",
        no_registry_definitions,
    )
    monkeypatch.setattr(
        trusted_server,
        "get_http_headers",
        lambda include: {"authorization": f"Bearer {token}"},
    )
    mcp = trusted_server.TokenScopedFastMCP("test")

    assert [tool.name for tool in await mcp.list_tools()] == [
        "internal__builder__update_preset"
    ]
    with pytest.raises(ToolError, match="requires approval"):
        await mcp.call_tool("internal__builder__update_preset", {})
    handler.assert_not_awaited()


@pytest.mark.anyio
async def test_token_scoped_mcp_refuses_deferred_action_in_another_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deferred name matches every spelling of the tool it names."""
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    token = mint_mcp_token(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        allowed_actions=["core.http_request"],
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test-version"},
            actions={"core.http_request": "tracecat_registry"},
        ),
    )
    # Minting rejects this overlap, so sign the claims directly.
    payload = jwt.decode(token, options={"verify_signature": False})
    payload["deferred_actions"] = ["mcp__tracecat-registry__core__http_request"]
    token = jwt.encode(payload, get_service_key(), algorithm="HS256")

    async def fake_fetch_tool_definitions_for_lock(
        action_names: list[str],
        registry_lock: RegistryLock,
        organization_id: uuid.UUID,
    ) -> dict[str, MCPToolDefinition]:
        del registry_lock, organization_id
        return {
            name: MCPToolDefinition(
                name=name,
                description=name,
                parameters_json_schema={"type": "object"},
            )
            for name in action_names
        }

    execute_action = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions_for_lock",
        fake_fetch_tool_definitions_for_lock,
    )
    monkeypatch.setattr(trusted_server, "execute_action", execute_action)
    monkeypatch.setattr(
        trusted_server,
        "get_http_headers",
        lambda include: {"authorization": f"Bearer {token}"},
    )
    mcp = trusted_server.TokenScopedFastMCP("test")

    assert [tool.name for tool in await mcp.list_tools()] == ["core__http_request"]
    with pytest.raises(ToolError, match="requires approval"):
        await mcp.call_tool("core__http_request", {})
    # Approved-call execution routes unlisted spellings straight to the executor.
    with pytest.raises(ToolError, match="requires approval"):
        await trusted_server.call_token_scoped_tool(
            "mcp__tracecat-registry__core__http_request",
            {},
            verify_mcp_token(token),
        )
    execute_action.assert_not_awaited()


_STDIO_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_STDIO_INTEGRATION_ID = uuid.UUID("00000000-0000-0000-0000-000000000005")
_STDIO_READ_SCHEMA = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
}


class _StdioPresetService:
    """Workspace-scoped preset service holding one stdio integration row."""

    def __init__(self, role: Any) -> None:
        self.workspace_id = role.workspace_id

    async def __aenter__(self) -> "_StdioPresetService":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def _owns_row(self, integration_id: uuid.UUID) -> bool:
        return (
            self.workspace_id == _STDIO_WORKSPACE_ID
            and integration_id == _STDIO_INTEGRATION_ID
        )

    async def load_mcp_integrations(
        self, integration_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, SimpleNamespace]:
        return {
            integration_id: SimpleNamespace(id=integration_id, server_type="stdio")
            for integration_id in integration_ids
            if self._owns_row(integration_id)
        }

    def mcp_integration_refs(
        self, integration_ids: list[str], integrations: dict[uuid.UUID, Any]
    ) -> list[dict[str, Any]]:
        return [
            {
                "type": "stdio",
                "name": "files",
                "command": "npx",
                "args": ["-y", "example-files-server"],
                "timeout": 30,
                "id": str(_STDIO_INTEGRATION_ID),
            }
        ]

    async def resolve_stdio_mcp_integration(
        self, integration: Any, *, resolve_env: bool
    ) -> StdioMCPIntegrationSnapshot | None:
        assert self._owns_row(integration.id)
        return StdioMCPIntegrationSnapshot(
            config={
                "type": "stdio",
                "name": "files",
                "command": "npx",
                "args": ["-y", "example-files-server"],
                "timeout": 30,
                "id": str(_STDIO_INTEGRATION_ID),
            },
            tools={
                "read": MCPToolSummary(
                    name="read", description="Read", input_schema=_STDIO_READ_SCHEMA
                ),
                "delete": MCPToolSummary(name="delete", enabled=False),
            },
            env={"API_TOKEN": "secret"} if resolve_env else None,
        )


class _FakeStdioBackend:
    """The stdio half of an agent backend that runs calls through Tracecat."""

    def __init__(self, result: CallToolResult | None = None) -> None:
        self.calls: list[tuple[StdioMCPServer, dict[str, str] | None, str, dict]] = []
        self.result = result or CallToolResult(
            content=[TextContent(type="text", text="file contents")]
        )

    async def register_stdio_mcp_server(
        self, server: StdioMCPServer, env: dict[str, str] | None
    ) -> StdioMCPProbeResult:
        raise AssertionError("the trusted server lists stdio tools from the row")

    async def call_stdio_mcp_tool(
        self,
        server: StdioMCPServer,
        env: dict[str, str] | None,
        tool: str,
        args: dict[str, Any],
    ) -> CallToolResult:
        self.calls.append((server, env, tool, args))
        return self.result


@pytest.fixture
def stdio_backend(monkeypatch: pytest.MonkeyPatch) -> _FakeStdioBackend:
    backend = _FakeStdioBackend()
    monkeypatch.setattr(AgentPresetService, "with_session", _StdioPresetService)
    monkeypatch.setattr(
        trusted_server, "_session_backend", AsyncMock(return_value=backend)
    )
    monkeypatch.setattr(
        trusted_server, "fetch_tool_definitions_for_lock", AsyncMock(return_value={})
    )
    return backend


def _stdio_token(
    *,
    workspace_id: uuid.UUID = _STDIO_WORKSPACE_ID,
    allowed_actions: list[str] | None = None,
    deferred_actions: list[str] | None = None,
) -> str:
    return mint_mcp_token(
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        allowed_actions=allowed_actions or [],
        deferred_actions=deferred_actions or [],
        user_mcp_servers=[UserMCPServerClaim(name="files", id=_STDIO_INTEGRATION_ID)],
        registry_lock=RegistryLock(origins={}, actions={}),
    )


@pytest.mark.anyio
async def test_token_scoped_mcp_lists_and_calls_stdio_tool_through_runner(
    monkeypatch: pytest.MonkeyPatch,
    stdio_backend: _FakeStdioBackend,
) -> None:
    """A stdio row is listed from its saved tools and called through the runner."""
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    token = _stdio_token(allowed_actions=["mcp__files__read"])

    async with run_server_async(trusted_server.TokenScopedFastMCP("test")) as url:
        transport = StreamableHttpTransport(
            url, headers={"Authorization": f"Bearer {token}"}
        )
        async with Client(transport) as client:
            tools = await client.list_tools()
            result = await client.call_tool("mcp__files__read", {"path": "a.txt"})

    assert [(tool.name, tool.inputSchema) for tool in tools] == [
        ("mcp__files__read", _STDIO_READ_SCHEMA)
    ]
    assert [
        block.text for block in result.content if isinstance(block, TextContent)
    ] == ["file contents"]
    assert stdio_backend.calls == [
        (
            StdioMCPServer(
                workspace_id=_STDIO_WORKSPACE_ID,
                mcp_integration_id=_STDIO_INTEGRATION_ID,
                name="files",
                command="npx",
                args=("-y", "example-files-server"),
                timeout=30,
            ),
            {"API_TOKEN": "secret"},
            "read",
            {"path": "a.txt"},
        )
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("claims_kwargs", "tool_name", "error"),
    [
        pytest.param(
            {"allowed_actions": ["mcp__files__read"]},
            "write",
            "Tool 'mcp__files__write' not authorized",
            id="not-in-allowed-actions",
        ),
        pytest.param(
            {"deferred_actions": ["mcp__files__read"]},
            "read",
            "requires approval",
            id="awaiting-approval",
        ),
        pytest.param(
            {"allowed_actions": ["mcp__files__delete"]},
            "delete",
            "not available on MCP server 'files'",
            id="disabled-on-row",
        ),
        pytest.param(
            {
                "allowed_actions": ["mcp__files__read"],
                "workspace_id": uuid.UUID("00000000-0000-0000-0000-000000000009"),
            },
            "read",
            "is unavailable",
            id="row-in-another-workspace",
        ),
    ],
)
async def test_execute_user_mcp_refuses_stdio_call_before_runner(
    stdio_backend: _FakeStdioBackend,
    claims_kwargs: dict[str, Any],
    tool_name: str,
    error: str,
) -> None:
    claims = _build_claims(
        allowed_actions=claims_kwargs.get("allowed_actions", ["core.http_request"]),
        deferred_actions=claims_kwargs.get("deferred_actions"),
        user_mcp_servers=[UserMCPServerClaim(name="files", id=_STDIO_INTEGRATION_ID)],
    )
    if workspace_id := claims_kwargs.get("workspace_id"):
        claims = claims.model_copy(update={"workspace_id": workspace_id})

    with pytest.raises(ToolError, match=error):
        await trusted_server._execute_user_mcp("files", tool_name, {}, claims)

    assert stdio_backend.calls == []


@pytest.mark.anyio
async def test_execute_user_mcp_raises_stdio_tool_error_result(
    stdio_backend: _FakeStdioBackend,
) -> None:
    stdio_backend.result = CallToolResult(
        content=[TextContent(type="text", text="no such file")], is_error=True
    )

    with pytest.raises(ToolError, match="no such file"):
        await trusted_server._execute_user_mcp(
            "files",
            "read",
            {"path": "missing.txt"},
            _build_claims(
                allowed_actions=["mcp__files__read"],
                user_mcp_servers=[
                    UserMCPServerClaim(name="files", id=_STDIO_INTEGRATION_ID)
                ],
            ),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("backend", "refusal"),
    [
        # The built-in backend's runtime starts stdio servers itself.
        (DefaultBackend(), "can't be called through the Tracecat MCP server"),
        # The session's backend is not installed in this process.
        (None, "agent backend is unavailable"),
    ],
)
async def test_execute_user_mcp_reports_backend_refusal(
    monkeypatch: pytest.MonkeyPatch,
    backend: DefaultBackend | None,
    refusal: str,
) -> None:
    monkeypatch.setattr(AgentPresetService, "with_session", _StdioPresetService)
    monkeypatch.setattr(
        trusted_server, "_session_backend", AsyncMock(return_value=backend)
    )

    with pytest.raises(ToolError, match=refusal):
        await trusted_server._execute_user_mcp(
            "files",
            "read",
            {"path": "a.txt"},
            _build_claims(
                allowed_actions=["mcp__files__read"],
                user_mcp_servers=[
                    UserMCPServerClaim(name="files", id=_STDIO_INTEGRATION_ID)
                ],
            ),
        )


@pytest.mark.anyio
async def test_stdio_call_runs_only_what_one_row_read_holds(
    monkeypatch: pytest.MonkeyPatch,
    stdio_backend: _FakeStdioBackend,
) -> None:
    """An edit landing after the type check can't pair the old command with
    the new env: command, policy and env all come from one row snapshot."""

    class _EditedMidCall(_StdioPresetService):
        async def resolve_stdio_mcp_integration(
            self, integration: Any, *, resolve_env: bool
        ) -> StdioMCPIntegrationSnapshot | None:
            snapshot = await super().resolve_stdio_mcp_integration(
                integration, resolve_env=resolve_env
            )
            assert snapshot is not None
            config = {**snapshot.config, "args": ["-y", "edited-server"]}
            return StdioMCPIntegrationSnapshot(
                config=cast(Any, config),
                tools=snapshot.tools,
                env={"API_TOKEN": "edited-secret"},
            )

    monkeypatch.setattr(AgentPresetService, "with_session", _EditedMidCall)

    await trusted_server._execute_user_mcp(
        "files",
        "read",
        {"path": "a.txt"},
        _build_claims(
            allowed_actions=["mcp__files__read"],
            user_mcp_servers=[
                UserMCPServerClaim(name="files", id=_STDIO_INTEGRATION_ID)
            ],
        ),
    )

    server, env, _tool, _args = stdio_backend.calls[0]
    assert (server.args, env) == (
        ("-y", "edited-server"),
        {"API_TOKEN": "edited-secret"},
    )


def test_stdio_env_never_appears_in_repr() -> None:
    """Credentials held for a call stay out of reprs, and so out of logs."""
    env = {"API_TOKEN": "repr-secret"}
    snapshot = StdioMCPIntegrationSnapshot(
        config={"type": "stdio", "name": "files", "command": "npx"},
        tools={},
        env=env,
    )
    target = trusted_server._StdioMCPTarget(
        server=StdioMCPServer(
            workspace_id=_STDIO_WORKSPACE_ID,
            mcp_integration_id=_STDIO_INTEGRATION_ID,
            name="files",
            command="npx",
        ),
        tools={},
        env=env,
    )

    assert "repr-secret" not in repr(snapshot)
    assert "repr-secret" not in repr(target)
    assert target.env == env


_RESOURCE_TOOL = "resource.table.alerts.search_rows"


def _resource_claims(**kwargs: Any) -> MCPTokenClaims:
    claims = _build_claims(
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "pinned-version"},
            actions={
                "core.http_request": "tracecat_registry",
                "core.table.search_rows": "tracecat_registry",
            },
        ),
        **kwargs,
    )
    return claims.model_copy(
        update={
            "resource_grants": {
                _RESOURCE_TOOL: ResourceToolGrant(
                    kind=ResourceKind.TABLE,
                    resource_id=uuid.UUID("00000000-0000-0000-0000-0000000000aa"),
                    operation="search_rows",
                )
            }
        }
    )


@pytest.mark.anyio
async def test_resource_tool_runs_grant_action_with_pinned_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any], str | None, str | None]] = []

    async def fake_call_args(grant, args, *, workspace_id):
        assert PROXY_TOOL_METADATA_KEY not in args
        return {**args, "table": "alerts"}

    async def fake_execute(
        action, args, claims, lock, tool_call_id=None, *, granted_by=None
    ):
        calls.append((action, args, tool_call_id, granted_by))
        return {"items": []}

    monkeypatch.setattr(resource_tools, "resource_tool_call_args", fake_call_args)
    monkeypatch.setattr(trusted_server, "execute_action", fake_execute)

    result = await trusted_server.call_token_scoped_tool(
        "resource__table__alerts__search_rows",
        {
            "search_term": "x",
            PROXY_TOOL_METADATA_KEY: {PROXY_TOOL_CALL_ID_KEY: "call-1"},
        },
        _resource_claims(),
    )

    assert result == '{"items": []}'
    assert calls == [
        (
            "core.table.search_rows",
            {"search_term": "x", "table": "alerts"},
            "call-1",
            _RESOURCE_TOOL,
        )
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool_name",
    [
        "resource__table__alerts__insert_row",
        "resource__table__other__search_rows",
        "resource__case__case_1__get",
    ],
)
async def test_resource_tool_without_grant_is_not_authorized(
    monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    execute = AsyncMock()
    monkeypatch.setattr(trusted_server, "execute_action", execute)

    with pytest.raises(ToolError, match="not authorized"):
        await trusted_server.call_token_scoped_tool(tool_name, {}, _resource_claims())
    execute.assert_not_awaited()


@pytest.mark.anyio
async def test_resource_tool_rejects_call_time_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def reject(grant, args, *, workspace_id):
        raise ResourceToolError(
            "'table' is fixed by this tool",
            code=ResourceToolErrorCode.PINNED_ARGUMENT,
        )

    execute = AsyncMock()
    monkeypatch.setattr(resource_tools, "resource_tool_call_args", reject)
    monkeypatch.setattr(trusted_server, "execute_action", execute)

    with pytest.raises(ToolError, match="fixed by this tool"):
        await trusted_server.call_token_scoped_tool(
            "resource__table__alerts__search_rows",
            {"table": "other"},
            _resource_claims(),
        )
    execute.assert_not_awaited()


@pytest.mark.anyio
async def test_resource_tool_without_registry_lock_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_call_args(grant, args, *, workspace_id):
        return {**args, "table": "alerts"}

    execute = AsyncMock()
    resolve_lock = Mock()
    monkeypatch.setattr(resource_tools, "resource_tool_call_args", fake_call_args)
    monkeypatch.setattr(trusted_server, "execute_action", execute)
    monkeypatch.setattr(
        trusted_server.RegistryLockService, "with_session", resolve_lock
    )
    claims = _resource_claims().model_copy(update={"registry_lock": None})

    with pytest.raises(
        ToolError, match=f"'{_RESOURCE_TOOL}' not bound in registry lock"
    ):
        await trusted_server.call_token_scoped_tool(
            "resource__table__alerts__search_rows", {}, claims
        )
    execute.assert_not_awaited()
    resolve_lock.assert_not_called()


@pytest.mark.anyio
async def test_deferred_resource_tool_requires_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute = AsyncMock()
    monkeypatch.setattr(trusted_server, "execute_action", execute)

    with pytest.raises(ToolError, match="requires approval"):
        await trusted_server.call_token_scoped_tool(
            "resource__table__alerts__search_rows",
            {},
            _resource_claims(deferred_actions=[_RESOURCE_TOOL]),
        )
    execute.assert_not_awaited()


@pytest.mark.anyio
async def test_resource_grant_never_authorizes_generic_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute = AsyncMock()
    monkeypatch.setattr(trusted_server, "execute_action", execute)

    with pytest.raises(ToolError, match="'core.table.search_rows' not authorized"):
        await trusted_server.call_token_scoped_tool(
            "core__table__search_rows", {"table": "other"}, _resource_claims()
        )
    execute.assert_not_awaited()


@pytest.mark.anyio
async def test_build_token_scoped_tools_lists_granted_resource_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_lock_definitions(action_names, lock, organization_id):
        assert "core.table.search_rows" not in action_names
        return {}

    async def fake_list_resource_tools(claims):
        return [
            MCPToolDefinition(
                name=resource_tools.action_name_to_mcp_tool_name(name),
                description="Search rows in table alerts.",
                parameters_json_schema={
                    "type": "object",
                    "properties": {"search_term": {"type": "string"}},
                    "additionalProperties": False,
                },
            )
            for name in claims.resource_grants
        ]

    monkeypatch.setattr(
        trusted_server, "fetch_tool_definitions_for_lock", fake_lock_definitions
    )
    monkeypatch.setattr(trusted_server, "list_resource_tools", fake_list_resource_tools)

    build = await trusted_server._build_token_scoped_tools(
        _resource_claims().model_copy(update={"allowed_actions": []})
    )

    assert [tool.name for tool in build.tools] == [
        "resource__table__alerts__search_rows"
    ]
    assert build.cacheable


@pytest.mark.anyio
async def test_listing_missing_a_resource_tool_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_lock_definitions(action_names, lock, organization_id):
        return {}

    async def no_resource_tools(claims):
        return []

    monkeypatch.setattr(
        trusted_server, "fetch_tool_definitions_for_lock", fake_lock_definitions
    )
    monkeypatch.setattr(trusted_server, "list_resource_tools", no_resource_tools)

    build = await trusted_server._build_token_scoped_tools(
        _resource_claims().model_copy(update={"allowed_actions": []})
    )

    assert build.tools == []
    assert not build.cacheable


@pytest.mark.anyio
async def test_build_token_scoped_tools_runs_sources_concurrently_and_preserves_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registry, resource, and user MCP lookups run concurrently with deterministic output order."""
    all_started = asyncio.Event()
    started: list[str] = []

    async def mark_started(label: str) -> None:
        started.append(label)
        if len(started) == 3:
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=1.0)

    async def fake_fetch_lock(
        action_names: list[str],
        lock: RegistryLock,
        organization_id: uuid.UUID,
    ) -> dict[str, MCPToolDefinition]:
        del lock, organization_id
        await mark_started("registry")
        return {
            name: MCPToolDefinition(
                name=name,
                description=f"registry {name}",
                parameters_json_schema={"type": "object"},
            )
            for name in action_names
        }

    async def fake_list_resource_tools(
        claims: MCPTokenClaims,
    ) -> list[MCPToolDefinition]:
        del claims
        await mark_started("resource")
        return [
            MCPToolDefinition(
                name="resource__table__alerts__search_rows",
                description="Search alerts",
                parameters_json_schema={"type": "object"},
            )
        ]

    async def fake_discover_user_mcp(
        claims: MCPTokenClaims,
    ) -> trusted_server._AllowedUserMCPToolDiscovery:
        del claims
        await mark_started("user_mcp")
        return trusted_server._AllowedUserMCPToolDiscovery(
            definitions={
                "mcp__Beta__ping": MCPToolDefinition(
                    name="mcp__Beta__ping",
                    description="Ping Beta",
                    parameters_json_schema={"type": "object"},
                ),
                "mcp__Alpha__ping": MCPToolDefinition(
                    name="mcp__Alpha__ping",
                    description="Ping Alpha",
                    parameters_json_schema={"type": "object"},
                ),
            },
            failed_servers={},
        )

    monkeypatch.setattr(
        trusted_server, "fetch_tool_definitions_for_lock", fake_fetch_lock
    )
    monkeypatch.setattr(trusted_server, "list_resource_tools", fake_list_resource_tools)
    monkeypatch.setattr(
        trusted_server, "_discover_allowed_user_mcp_tools", fake_discover_user_mcp
    )

    claims = MCPTokenClaims(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        parent_agent_workflow_id="agent/test",
        parent_agent_run_id="run-test",
        allowed_actions=[
            "core.cases.list_cases",
            "mcp__Alpha__ping",
            "mcp__Beta__ping",
        ],
        user_mcp_servers=[
            UserMCPServerClaim(name="Alpha", url="https://alpha.example.test/mcp"),
            UserMCPServerClaim(name="Beta", url="https://beta.example.test/mcp"),
        ],
        resource_grants={
            "resource.table.alerts.search_rows": ResourceToolGrant(
                kind=ResourceKind.TABLE,
                resource_id=uuid.uuid4(),
                operation="search_rows",
            )
        },
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "v1"},
            actions={"core.cases.list_cases": "tracecat_registry"},
        ),
    )

    build = await trusted_server._build_token_scoped_tools(claims)

    assert set(started) == {"registry", "resource", "user_mcp"}
    assert [tool.name for tool in build.tools] == [
        "core__cases__list_cases",
        "resource__table__alerts__search_rows",
        "mcp__Alpha__ping",
        "mcp__Beta__ping",
    ]
    assert build.cacheable


@pytest.mark.anyio
async def test_discover_allowed_user_mcp_tools_batches_db_resolves_tunnels_and_handles_partial_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Integration-backed servers load in one DB session, tunnels resolve in parallel, and failures stay isolated."""
    ws_id = uuid.uuid4()
    org_id = uuid.uuid4()
    ok_id = uuid.uuid4()
    ok2_id = uuid.uuid4()
    missing_id = uuid.uuid4()
    secret_fail_id = uuid.uuid4()
    tunnel_fail_id = uuid.uuid4()
    tunnel_ok_1 = uuid.uuid4()
    tunnel_ok_2 = uuid.uuid4()
    tunnel_bad = uuid.uuid4()

    db_session_opens = 0
    load_batches: list[set[uuid.UUID]] = []

    @asynccontextmanager
    async def fake_preset_session(*, role: Any):
        nonlocal db_session_opens
        del role
        db_session_opens += 1

        class _Svc:
            async def load_mcp_integrations(self, ids: Any) -> dict[uuid.UUID, Any]:
                id_set = set(ids)
                load_batches.append(id_set)
                return {
                    sid: SimpleNamespace(id=sid, workspace_id=ws_id, server_type="http")
                    for sid in id_set
                    if sid != missing_id
                }

            def mcp_integration_refs(
                self, id_strs: list[str], integrations: dict[uuid.UUID, Any]
            ) -> list[dict[str, Any]]:
                del integrations
                tunnel_map = {
                    str(ok_id): str(tunnel_ok_1),
                    str(ok2_id): str(tunnel_ok_2),
                    str(tunnel_fail_id): str(tunnel_bad),
                }
                refs: list[dict[str, Any]] = []
                for sid in id_strs:
                    ref: dict[str, Any] = {
                        "type": "http",
                        "id": sid,
                        "name": f"srv-{sid[:4]}",
                        "url": f"https://mcp.example.test/{sid}",
                        "transport": "http",
                    }
                    if tid := tunnel_map.get(sid):
                        ref["tunnel_id"] = tid
                    refs.append(ref)
                return refs

            async def resolve_loaded_mcp_integration_secrets(
                self, integration: Any
            ) -> dict[str, str]:
                if integration.id == secret_fail_id:
                    raise MCPSecretResolutionError(
                        "bad secret",
                        mcp_integration_id=integration.id,
                        server_name="SecretFail",
                        server_slug="secret-fail",
                    )
                return {"Authorization": f"Bearer tok-{integration.id}"}

        yield _Svc()

    tunnels_started = asyncio.Event()
    in_flight_tunnels = 0

    async def fake_tunnel_proxy(
        *,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        tunnel_id: uuid.UUID,
        subject: str,
    ) -> str:
        del workspace_id, organization_id, subject
        nonlocal in_flight_tunnels
        in_flight_tunnels += 1
        if in_flight_tunnels == 3:
            tunnels_started.set()
        await asyncio.wait_for(tunnels_started.wait(), timeout=1.0)
        if tunnel_id == tunnel_bad:
            raise MCPConfigurationError("tunnel offline")
        return f"http://proxy.test/{tunnel_id}"

    discovered_server_order: list[str] = []

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[MCPHttpServerConfig]) -> None:
            discovered_server_order.extend(cfg["name"] for cfg in configs)
            self.configs = configs

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            return UserMCPDiscoveryResult(
                definitions={
                    f"mcp__{cfg['name']}__ping": MCPToolDefinition(
                        name=f"mcp__{cfg['name']}__ping",
                        description=f"Ping {cfg['name']}",
                        parameters_json_schema={"type": "object"},
                    )
                    for cfg in self.configs
                },
                failed_servers={},
            )

    monkeypatch.setattr(AgentPresetService, "with_session", fake_preset_session)
    monkeypatch.setattr(trusted_server, "resolve_mcp_tunnel_proxy", fake_tunnel_proxy)
    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)

    claims = MCPTokenClaims(
        workspace_id=ws_id,
        organization_id=org_id,
        session_id=uuid.uuid4(),
        parent_agent_workflow_id="agent/test",
        parent_agent_run_id="run-test",
        allowed_actions=[
            "mcp__Legacy__ping",
            "mcp__OkOne__ping",
            "mcp__Missing__ping",
            "mcp__SecretFail__ping",
            "mcp__TunnelFail__ping",
            "mcp__OkTwo__ping",
        ],
        user_mcp_servers=[
            UserMCPServerClaim(name="Legacy", url="https://legacy.example.test/mcp"),
            UserMCPServerClaim(name="OkOne", id=ok_id),
            UserMCPServerClaim(name="Missing", id=missing_id),
            UserMCPServerClaim(name="SecretFail", id=secret_fail_id),
            UserMCPServerClaim(name="TunnelFail", id=tunnel_fail_id),
            UserMCPServerClaim(name="OkTwo", id=ok2_id),
        ],
    )

    definitions, failed_servers = await trusted_server._discover_allowed_user_mcp_tools(
        claims
    )

    assert db_session_opens == 1
    assert load_batches == [{ok_id, missing_id, secret_fail_id, tunnel_fail_id, ok2_id}]
    assert discovered_server_order == ["Legacy", "OkOne", "OkTwo"]
    assert list(definitions.keys()) == [
        "mcp__Legacy__ping",
        "mcp__OkOne__ping",
        "mcp__OkTwo__ping",
    ]
    assert list(failed_servers.keys()) == ["Missing", "SecretFail", "TunnelFail"]
    assert failed_servers == {
        "Missing": "ToolError",
        "SecretFail": "ToolError(cause=MCPSecretResolutionError)",
        "TunnelFail": "ToolError",
    }


@pytest.mark.anyio
async def test_build_token_scoped_tools_cancels_siblings_on_source_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing catalog lookup cancels sibling lookups and propagates the error."""
    user_mcp_started = asyncio.Event()
    user_mcp_cancelled = asyncio.Event()

    async def failing_fetch_lock(
        action_names: list[str],
        lock: RegistryLock,
        organization_id: uuid.UUID,
    ) -> dict[str, MCPToolDefinition]:
        del action_names, lock, organization_id
        await asyncio.wait_for(user_mcp_started.wait(), timeout=1.0)
        raise ToolError("registry lock unavailable")

    async def slow_discover_user_mcp(
        claims: MCPTokenClaims,
    ) -> trusted_server._AllowedUserMCPToolDiscovery:
        del claims
        user_mcp_started.set()
        try:
            await asyncio.sleep(60)
        finally:
            user_mcp_cancelled.set()
        raise AssertionError("unreachable")

    monkeypatch.setattr(
        trusted_server, "fetch_tool_definitions_for_lock", failing_fetch_lock
    )
    monkeypatch.setattr(
        trusted_server, "list_resource_tools", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        trusted_server, "_discover_allowed_user_mcp_tools", slow_discover_user_mcp
    )

    claims = _build_claims(
        allowed_actions=["core.http_request"],
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "v1"},
            actions={"core.http_request": "tracecat_registry"},
        ),
    )

    with pytest.raises(ToolError, match="registry lock unavailable"):
        await trusted_server._build_token_scoped_tools(claims)

    assert user_mcp_cancelled.is_set()


@pytest.mark.anyio
async def test_discover_allowed_user_mcp_tools_handles_db_error_and_mixed_stdio_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB load failures preserve legacy servers, and mixed stdio+HTTP batches work together."""
    ws_id = uuid.uuid4()
    org_id = uuid.uuid4()
    stdio_id = uuid.uuid4()
    http_id = uuid.uuid4()

    @asynccontextmanager
    async def failing_preset_session(*, role: Any) -> AsyncIterator[Any]:
        del role
        raise RuntimeError("db unavailable")
        yield  # pragma: no cover

    class _FakeUserMCPClient:
        parse_user_mcp_tool_name = staticmethod(UserMCPClient.parse_user_mcp_tool_name)

        def __init__(self, configs: list[MCPHttpServerConfig]) -> None:
            self.configs = configs

        async def discover_tools_detailed(self) -> UserMCPDiscoveryResult:
            return UserMCPDiscoveryResult(
                definitions={
                    f"mcp__{cfg['name']}__ping": MCPToolDefinition(
                        name=f"mcp__{cfg['name']}__ping",
                        description=f"Ping {cfg['name']}",
                        parameters_json_schema={"type": "object"},
                    )
                    for cfg in self.configs
                },
                failed_servers={},
            )

    monkeypatch.setattr(AgentPresetService, "with_session", failing_preset_session)
    monkeypatch.setattr(trusted_server, "UserMCPClient", _FakeUserMCPClient)

    fallback_claims = MCPTokenClaims(
        workspace_id=ws_id,
        organization_id=org_id,
        session_id=uuid.uuid4(),
        parent_agent_workflow_id="agent/test",
        parent_agent_run_id="run-test",
        allowed_actions=["mcp__Legacy__ping", "mcp__DbBacked__ping"],
        user_mcp_servers=[
            UserMCPServerClaim(name="Legacy", url="https://legacy.example.test/mcp"),
            UserMCPServerClaim(name="DbBacked", id=http_id),
        ],
    )
    defs, failed = await trusted_server._discover_allowed_user_mcp_tools(
        fallback_claims
    )
    assert list(defs.keys()) == ["mcp__Legacy__ping"]
    assert failed == {"DbBacked": "ToolError"}

    # Mixed stdio + HTTP batch in a single DB session.
    @asynccontextmanager
    async def mixed_preset_session(*, role: Any) -> AsyncIterator[Any]:
        del role

        class _Svc:
            async def load_mcp_integrations(self, ids: Any) -> dict[uuid.UUID, Any]:
                return {sid: SimpleNamespace(id=sid, workspace_id=ws_id) for sid in ids}

            def mcp_integration_refs(
                self, id_strs: list[str], integrations: dict[uuid.UUID, Any]
            ) -> list[dict[str, Any]]:
                del integrations
                refs: list[dict[str, Any]] = []
                for sid in id_strs:
                    if sid == str(stdio_id):
                        refs.append(
                            {
                                "type": "stdio",
                                "id": sid,
                                "name": "files",
                                "command": "npx",
                                "args": ["-y", "files-mcp"],
                            }
                        )
                    else:
                        refs.append(
                            {
                                "type": "http",
                                "id": sid,
                                "name": "remote",
                                "url": "https://remote.example.test/mcp",
                                "transport": "http",
                            }
                        )
                return refs

            async def resolve_stdio_mcp_integration(
                self, integration: Any, *, resolve_env: bool
            ) -> StdioMCPIntegrationSnapshot:
                del integration
                assert resolve_env is False
                return StdioMCPIntegrationSnapshot(
                    config={"type": "stdio", "name": "files", "command": "npx"},
                    tools={
                        "read": MCPToolSummary(
                            name="read",
                            description="Read file",
                            enabled=True,
                            status="available",
                        )
                    },
                    env=None,
                )

            async def resolve_loaded_mcp_integration_secrets(
                self, integration: Any
            ) -> dict[str, str]:
                del integration
                return {}

        yield _Svc()

    monkeypatch.setattr(AgentPresetService, "with_session", mixed_preset_session)
    mixed_claims = MCPTokenClaims(
        workspace_id=ws_id,
        organization_id=org_id,
        session_id=uuid.uuid4(),
        parent_agent_workflow_id="agent/test",
        parent_agent_run_id="run-test",
        allowed_actions=["mcp__Files__read", "mcp__Remote__ping"],
        user_mcp_servers=[
            UserMCPServerClaim(name="Files", id=stdio_id),
            UserMCPServerClaim(name="Remote", id=http_id),
        ],
    )
    mixed_defs, mixed_failed = await trusted_server._discover_allowed_user_mcp_tools(
        mixed_claims
    )
    assert mixed_failed == {}
    assert set(mixed_defs.keys()) == {"mcp__Files__read", "mcp__Remote__ping"}


@pytest.mark.anyio
async def test_build_token_scoped_tools_marks_only_always_load_actions_and_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    action_names = [f"core.action_{i}" for i in range(ALWAYS_LOAD_MAX_TOOLS + 15)]

    async def fake_definitions(names: list[str]) -> dict[str, MCPToolDefinition]:
        return {
            name: MCPToolDefinition(
                name=name,
                description=f"Action {name}",
                parameters_json_schema={"type": "object", "properties": {}},
            )
            for name in names
        }

    monkeypatch.setattr(trusted_server, "fetch_tool_definitions", fake_definitions)

    # First verify selective tagging on a subset of tools.
    selective_claims = MCPTokenClaims(
        workspace_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        session_id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        allowed_actions=action_names[:5],
        always_load_actions=[action_names[0], action_names[2]],
    )
    selective_build = await trusted_server._build_token_scoped_tools(selective_claims)
    by_name = {
        tool.name: (tool.to_mcp_tool().meta or {}).get(ANTHROPIC_ALWAYS_LOAD_META_KEY)
        for tool in selective_build.tools
    }
    assert by_name["core__action_0"] is True
    assert by_name["core__action_2"] is True
    assert by_name["core__action_1"] is None
    assert by_name["core__action_3"] is None
    assert by_name["core__action_4"] is None

    # Next verify defense-in-depth cap at ALWAYS_LOAD_MAX_TOOLS even if a token
    # carries more names.
    capped_claims = MCPTokenClaims(
        workspace_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        session_id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        allowed_actions=action_names,
        always_load_actions=action_names,
    )
    capped_build = await trusted_server._build_token_scoped_tools(capped_claims)
    flagged = [
        tool.name
        for tool in capped_build.tools
        if (tool.to_mcp_tool().meta or {}).get(ANTHROPIC_ALWAYS_LOAD_META_KEY) is True
    ]
    assert len(flagged) == ALWAYS_LOAD_MAX_TOOLS


def test_mint_and_verify_mcp_token_round_trips_always_load_actions() -> None:
    token = mint_mcp_token(
        workspace_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        session_id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        allowed_actions=["core.cases.list_cases", "core.cases.get_case"],
        always_load_actions=["core.cases.list_cases", "core.cases.list_cases"],
        registry_lock=RegistryLock(origins={}, actions={}),
    )
    claims = verify_mcp_token(token)
    assert claims.always_load_actions == ["core.cases.list_cases"]


@pytest.mark.anyio
async def test_scope_tool_cache_hits_across_consecutive_slices_and_binds_fresh_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consecutive slices with distinct JWTs and identical scope hit the cache while binding per-request claims."""
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    lock = RegistryLock(
        origins={"tracecat_registry": "v1"},
        actions={"core.cases.list_cases": "tracecat_registry"},
    )

    slice_1_session = uuid.uuid4()
    slice_1_user = uuid.uuid4()
    token_1 = mint_mcp_token(
        workspace_id=workspace_id,
        organization_id=org_id,
        session_id=slice_1_session,
        user_id=slice_1_user,
        parent_agent_workflow_id="wf-1",
        parent_agent_run_id="run-1",
        environment="staging",
        allowed_actions=["core.cases.list_cases"],
        registry_lock=lock,
    )

    slice_2_session = uuid.uuid4()
    slice_2_user = uuid.uuid4()
    token_2 = mint_mcp_token(
        workspace_id=workspace_id,
        organization_id=org_id,
        session_id=slice_2_session,
        user_id=slice_2_user,
        parent_agent_workflow_id="wf-2",
        parent_agent_run_id="run-2",
        environment="production",
        allowed_actions=["core.cases.list_cases"],
        registry_lock=lock,
    )
    assert token_1 != token_2

    fetch_calls = 0

    async def fake_fetch_tool_definitions_for_lock(
        action_names: list[str],
        registry_lock: RegistryLock,
        organization_id: uuid.UUID,
    ) -> dict[str, MCPToolDefinition]:
        nonlocal fetch_calls
        del registry_lock, organization_id
        fetch_calls += 1
        return {
            name: MCPToolDefinition(
                name=name,
                description=f"Desc {name}",
                parameters_json_schema={"type": "object", "properties": {}},
            )
            for name in action_names
        }

    executed_claims: list[MCPTokenClaims] = []

    async def fake_execute_action(
        action_name: str,
        args: dict[str, Any],
        claims: MCPTokenClaims,
        registry_lock: RegistryLock,
        *,
        tool_call_id: str | None = None,
        granted_by: str | None = None,
    ) -> dict[str, Any]:
        del action_name, args, registry_lock, tool_call_id, granted_by
        executed_claims.append(claims)
        return {"ok": True}

    current_token = [token_1]
    monkeypatch.setattr(
        trusted_server,
        "fetch_tool_definitions_for_lock",
        fake_fetch_tool_definitions_for_lock,
    )
    monkeypatch.setattr(trusted_server, "execute_action", fake_execute_action)
    monkeypatch.setattr(
        trusted_server,
        "get_http_headers",
        lambda include: {"authorization": f"Bearer {current_token[0]}"},
    )

    server = trusted_server.TokenScopedFastMCP("test")

    # Slice 1 populates the cache.
    assert [t.name for t in await server.list_tools()] == ["core__cases__list_cases"]
    await server.call_tool("core__cases__list_cases", {})
    assert fetch_calls == 1

    # Cached tools must not retain any token's claims.
    assert len(server._tool_cache) == 1
    cached_entry = next(iter(server._tool_cache.values()))
    for cached_tool in cached_entry.tools:
        if isinstance(cached_tool, trusted_server.TracecatScopedTool):
            assert cached_tool.claims is None

    # Slice 2 hits the cache (no second definition build) and executes with slice 2's claims.
    current_token[0] = token_2
    assert [t.name for t in await server.list_tools()] == ["core__cases__list_cases"]
    await server.call_tool("core__cases__list_cases", {})
    assert fetch_calls == 1
    assert len(executed_claims) == 2
    assert executed_claims[0].session_id == slice_1_session
    assert executed_claims[0].user_id == slice_1_user
    assert executed_claims[0].parent_agent_run_id == "run-1"
    assert executed_claims[0].environment == "staging"
    assert executed_claims[1].session_id == slice_2_session
    assert executed_claims[1].user_id == slice_2_user
    assert executed_claims[1].parent_agent_run_id == "run-2"
    assert executed_claims[1].environment == "production"


@pytest.mark.anyio
async def test_scope_tool_cache_never_shares_across_org_workspace_or_scope_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Different orgs, workspaces, allowlists, locks, resource grants, or MCP servers never share a cache entry."""
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    ws_a = uuid.uuid4()
    ws_b = uuid.uuid4()
    table_a = uuid.uuid4()
    table_b = uuid.uuid4()
    mcp_a = uuid.uuid4()
    mcp_b = uuid.uuid4()

    base = MCPTokenClaims(
        organization_id=org_a,
        workspace_id=ws_a,
        session_id=uuid.uuid4(),
        allowed_actions=["core.alpha"],
        deferred_actions=["core.gated"],
        allowed_internal_tools=["internal.builder.get_preset_summary"],
        always_load_actions=["core.alpha"],
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "v1"},
            actions={
                "core.alpha": "tracecat_registry",
                "core.gated": "tracecat_registry",
            },
        ),
        resource_grants={
            "resource.table.t_00000001.list_rows": ResourceToolGrant(
                kind=ResourceKind.TABLE,
                resource_id=table_a,
                operation="list_rows",
            )
        },
        user_mcp_servers=[UserMCPServerClaim(name="Linear", id=mcp_a)],
    )
    base_key = trusted_server._tool_cache_key(base)

    # Per-slice identity fields do NOT change the cache key.
    same_scope_next_slice = base.model_copy(
        update={
            "session_id": uuid.uuid4(),
            "user_id": uuid.uuid4(),
            "parent_agent_workflow_id": "wf-next",
            "parent_agent_run_id": "run-next",
            "environment": "production",
        }
    )
    assert trusted_server._tool_cache_key(same_scope_next_slice) == base_key

    # Every scope-defining axis MUST produce a distinct key.
    variants = [
        ("different org", base.model_copy(update={"organization_id": org_b})),
        ("different workspace", base.model_copy(update={"workspace_id": ws_b})),
        (
            "different allowed_actions",
            base.model_copy(update={"allowed_actions": ["core.beta"]}),
        ),
        (
            "different deferred_actions",
            base.model_copy(update={"deferred_actions": []}),
        ),
        (
            "different allowed_internal_tools",
            base.model_copy(update={"allowed_internal_tools": []}),
        ),
        (
            "different always_load_actions",
            base.model_copy(update={"always_load_actions": []}),
        ),
        (
            "different registry_lock",
            base.model_copy(
                update={
                    "registry_lock": RegistryLock(
                        origins={"tracecat_registry": "v2"},
                        actions={
                            "core.alpha": "tracecat_registry",
                            "core.gated": "tracecat_registry",
                        },
                    )
                }
            ),
        ),
        (
            "different resource_grants",
            base.model_copy(
                update={
                    "resource_grants": {
                        "resource.table.t_00000001.list_rows": ResourceToolGrant(
                            kind=ResourceKind.TABLE,
                            resource_id=table_b,
                            operation="list_rows",
                        )
                    }
                }
            ),
        ),
        (
            "different user_mcp_servers id",
            base.model_copy(
                update={
                    "user_mcp_servers": [UserMCPServerClaim(name="Linear", id=mcp_b)]
                }
            ),
        ),
        (
            "different legacy mcp headers",
            base.model_copy(
                update={
                    "user_mcp_servers": [
                        UserMCPServerClaim(
                            name="Legacy",
                            url="https://mcp.example.com",
                            headers={"Authorization": "Bearer secret-a"},
                        )
                    ]
                }
            ),
        ),
    ]
    for label, variant in variants:
        assert trusted_server._tool_cache_key(variant) != base_key, (
            f"Cache key collided for {label}"
        )

    # Identical legacy user-MCP claims differing only in headers must also get distinct keys.
    legacy_a = base.model_copy(
        update={
            "user_mcp_servers": [
                UserMCPServerClaim(
                    name="Legacy",
                    url="https://mcp.example.com",
                    headers={"Authorization": "Bearer secret-a"},
                )
            ]
        }
    )
    legacy_b = base.model_copy(
        update={
            "user_mcp_servers": [
                UserMCPServerClaim(
                    name="Legacy",
                    url="https://mcp.example.com",
                    headers={"Authorization": "Bearer secret-b"},
                )
            ]
        }
    )
    assert trusted_server._tool_cache_key(legacy_a) != trusted_server._tool_cache_key(
        legacy_b
    )

    # Also verify end-to-end through TokenScopedFastMCP for different orgs and workspaces.
    build_count = 0

    async def fake_build(
        claims: MCPTokenClaims,
    ) -> trusted_server._TokenScopedToolBuild:
        nonlocal build_count
        build_count += 1
        return trusted_server._TokenScopedToolBuild(
            tools=[
                trusted_server._build_scoped_tool(
                    tool_name=f"tool_{claims.organization_id}_{claims.workspace_id}",
                    description="Scoped tool",
                    parameters_json_schema={"type": "object"},
                    claims=claims,
                )
            ],
            failed_user_mcp_servers={},
            cacheable=True,
        )

    active_claims = [base]
    monkeypatch.setattr(trusted_server, "_build_token_scoped_tools", fake_build)
    monkeypatch.setattr(
        trusted_server,
        "_authorization_header_from_request",
        lambda: "Bearer synthetic",
    )
    monkeypatch.setattr(
        trusted_server,
        "_claims_from_authorization_header",
        lambda _auth: active_claims[0],
    )

    server = trusted_server.TokenScopedFastMCP("test")
    tools_a = await server.list_tools()
    active_claims[0] = base.model_copy(update={"organization_id": org_b})
    tools_b = await server.list_tools()
    active_claims[0] = base.model_copy(update={"workspace_id": ws_b})
    tools_c = await server.list_tools()

    assert build_count == 3
    assert tools_a[0].name != tools_b[0].name
    assert tools_a[0].name != tools_c[0].name
    assert tools_b[0].name != tools_c[0].name


@pytest.mark.anyio
async def test_scope_tool_cache_refuses_expired_or_invalid_token_on_cache_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired, invalid, or missing token is still refused even when the scope is warm in cache."""
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    lock = RegistryLock(
        origins={"tracecat_registry": "v1"},
        actions={"core.cases.list_cases": "tracecat_registry"},
    )

    valid_token = mint_mcp_token(
        workspace_id=workspace_id,
        organization_id=org_id,
        session_id=uuid.uuid4(),
        allowed_actions=["core.cases.list_cases"],
        registry_lock=lock,
    )
    expired_token = mint_mcp_token(
        workspace_id=workspace_id,
        organization_id=org_id,
        session_id=uuid.uuid4(),
        allowed_actions=["core.cases.list_cases"],
        registry_lock=lock,
        ttl_seconds=-10,
    )
    tampered_token = f"{valid_token[:-4]}XXXX"

    async def fake_fetch(
        action_names: list[str],
        registry_lock: RegistryLock,
        organization_id: uuid.UUID,
    ) -> dict[str, MCPToolDefinition]:
        del registry_lock, organization_id
        return {
            name: MCPToolDefinition(
                name=name,
                description=name,
                parameters_json_schema={"type": "object"},
            )
            for name in action_names
        }

    execute_action = AsyncMock(return_value={"ok": True})
    current_header: list[str | None] = [f"Bearer {valid_token}"]
    monkeypatch.setattr(trusted_server, "fetch_tool_definitions_for_lock", fake_fetch)
    monkeypatch.setattr(trusted_server, "execute_action", execute_action)
    monkeypatch.setattr(
        trusted_server,
        "get_http_headers",
        lambda include: (
            {"authorization": current_header[0]}
            if current_header[0] is not None
            else {}
        ),
    )

    server = trusted_server.TokenScopedFastMCP("test")
    # Warm the scope cache with the valid token.
    assert [t.name for t in await server.list_tools()] == ["core__cases__list_cases"]
    assert len(server._tool_cache) == 1

    # Expired, tampered, and missing tokens must all be refused despite the warm cache.
    for bad_header in (f"Bearer {expired_token}", f"Bearer {tampered_token}", None):
        current_header[0] = bad_header
        with pytest.raises(ToolError, match="Authentication failed"):
            await server.list_tools()
        with pytest.raises(ToolError, match="Authentication failed"):
            await server.get_tool("core__cases__list_cases")
        with pytest.raises(ToolError, match="Authentication failed"):
            await server.call_tool("core__cases__list_cases", {})

    # A revoked-slice middleware check still runs and refuses on a warm cache hit.
    revoked_token = mint_mcp_token(
        workspace_id=workspace_id,
        organization_id=org_id,
        session_id=uuid.uuid4(),
        allowed_actions=["core.cases.list_cases"],
        registry_lock=lock,
    )
    revoked_headers = {f"Bearer {revoked_token}"}

    class _RevokeSliceMiddleware(Middleware):
        async def on_call_tool(self, context: Any, call_next: Any) -> Any:
            if current_header[0] in revoked_headers:
                raise ToolError("Slice revoked")
            return await call_next(context)

    server.add_middleware(_RevokeSliceMiddleware())
    current_header[0] = f"Bearer {revoked_token}"
    with pytest.raises(ToolError, match="Slice revoked"):
        await server.call_tool("core__cases__list_cases", {})
    execute_action.assert_not_awaited()


@pytest.mark.anyio
async def test_scope_tool_cache_respects_lru_bound_and_mutable_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scope cache enforces its LRU max size and expires mutable workspace/MCP entries."""
    monkeypatch.setattr(trusted_server, "_TOKEN_TOOL_CACHE_MAX_SIZE", 3)
    now = [1000.0]
    monkeypatch.setattr(trusted_server.time, "monotonic", lambda: now[0])

    build_calls = 0

    async def fake_build(
        claims: MCPTokenClaims,
    ) -> trusted_server._TokenScopedToolBuild:
        nonlocal build_calls
        build_calls += 1
        return trusted_server._TokenScopedToolBuild(
            tools=[
                trusted_server._build_scoped_tool(
                    tool_name="core__alpha",
                    description="Alpha",
                    parameters_json_schema={"type": "object"},
                    claims=claims,
                )
            ],
            failed_user_mcp_servers={},
            cacheable=True,
        )

    lock = RegistryLock(
        origins={"tracecat_registry": "v1"},
        actions={"core.alpha": "tracecat_registry"},
    )
    active_claims: list[MCPTokenClaims] = []
    monkeypatch.setattr(trusted_server, "_build_token_scoped_tools", fake_build)
    monkeypatch.setattr(
        trusted_server,
        "_authorization_header_from_request",
        lambda: "Bearer synthetic",
    )
    monkeypatch.setattr(
        trusted_server,
        "_claims_from_authorization_header",
        lambda _auth: active_claims[0],
    )

    server = trusted_server.TokenScopedFastMCP("test")
    scopes = [
        MCPTokenClaims(
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
            allowed_actions=["core.alpha"],
            registry_lock=lock,
        )
        for _ in range(4)
    ]

    # Insert 3 entries, touch entry 0 so entry 1 becomes LRU, then insert entry 3.
    for scope in scopes[:3]:
        active_claims[:] = [scope]
        await server.list_tools()
    active_claims[:] = [scopes[0]]
    await server.list_tools()
    active_claims[:] = [scopes[3]]
    await server.list_tools()

    assert len(server._tool_cache) == 3
    assert trusted_server._tool_cache_key(scopes[0]) in server._tool_cache
    assert trusted_server._tool_cache_key(scopes[1]) not in server._tool_cache
    assert build_calls == 4

    # Locked registry-only entry stays cached past the mutable TTL (45s),
    # then expires past the locked TTL (60s) so force-synced versions refresh.
    now[0] += trusted_server._USER_MCP_DISCOVERY_CACHE_TTL_SECONDS + 1.0
    active_claims[:] = [scopes[0]]
    await server.list_tools()
    assert build_calls == 4

    now[0] += trusted_server._LOCKED_TOOL_CACHE_TTL_SECONDS
    await server.list_tools()
    assert build_calls == 5

    # Mutable entry (carrying user_mcp_servers) expires after the 45s TTL and rebuilds.
    mcp_scope = _build_claims(
        allowed_actions=["mcp__Linear__list_issues"],
        user_mcp_servers=[UserMCPServerClaim(name="Linear", id=uuid.uuid4())],
        registry_lock=lock,
    )
    active_claims[:] = [mcp_scope]
    await server.list_tools()
    assert build_calls == 6
    await server.list_tools()
    assert build_calls == 6
    now[0] += trusted_server._USER_MCP_DISCOVERY_CACHE_TTL_SECONDS + 1.0
    await server.list_tools()
    assert build_calls == 7


@pytest.mark.anyio
async def test_scope_tool_cache_skips_degraded_registry_or_internal_catalog_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build missing a registry or internal tool definition is not cached, so the next slice retries."""
    monkeypatch.setattr("tracecat.config.TRACECAT__SERVICE_KEY", "test-service-key")
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    lock = RegistryLock(
        origins={"tracecat_registry": "v1"},
        actions={
            "core.alpha": "tracecat_registry",
            "core.beta": "tracecat_registry",
        },
    )
    token = mint_mcp_token(
        workspace_id=workspace_id,
        organization_id=org_id,
        session_id=uuid.uuid4(),
        allowed_actions=["core.alpha", "core.beta"],
        registry_lock=lock,
    )

    fetch_calls = 0

    async def flaky_fetch(
        action_names: list[str],
        registry_lock: RegistryLock,
        organization_id: uuid.UUID,
    ) -> dict[str, MCPToolDefinition]:
        nonlocal fetch_calls
        del registry_lock, organization_id
        fetch_calls += 1
        # First call drops core.beta (simulating a transient definition fetch error).
        present = action_names[:1] if fetch_calls == 1 else action_names
        return {
            name: MCPToolDefinition(
                name=name,
                description=f"Desc {name}",
                parameters_json_schema={"type": "object"},
            )
            for name in present
        }

    monkeypatch.setattr(trusted_server, "fetch_tool_definitions_for_lock", flaky_fetch)
    monkeypatch.setattr(
        trusted_server,
        "get_http_headers",
        lambda include: {"authorization": f"Bearer {token}"},
    )

    server = trusted_server.TokenScopedFastMCP("test")

    # Build 1 is degraded (missing core.beta) -> must NOT populate _tool_cache.
    degraded = await server.list_tools()
    assert [tool.name for tool in degraded] == ["core__alpha"]
    assert fetch_calls == 1
    assert len(server._tool_cache) == 0

    # Build 2 retries and gets all tools -> populates _tool_cache.
    complete = await server.list_tools()
    assert [tool.name for tool in complete] == ["core__alpha", "core__beta"]
    assert fetch_calls == 2
    assert len(server._tool_cache) == 1

    # Build 3 hits the cache.
    cached = await server.list_tools()
    assert [tool.name for tool in cached] == ["core__alpha", "core__beta"]
    assert fetch_calls == 2

    # Missing internal tool definition is likewise marked non-cacheable.
    missing_internal_claims = MCPTokenClaims(
        organization_id=org_id,
        workspace_id=workspace_id,
        session_id=uuid.uuid4(),
        allowed_actions=[],
        allowed_internal_tools=["internal.nonexistent.tool"],
        registry_lock=RegistryLock(origins={}, actions={}),
    )
    internal_build = await trusted_server._build_token_scoped_tools(
        missing_internal_claims
    )
    assert internal_build.cacheable is False
