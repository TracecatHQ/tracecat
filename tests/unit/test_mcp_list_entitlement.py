"""Wire-path tests for ``MCPEntitlementListMiddleware`` on MCP ``tools/list``."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from tracecat import config
from tracecat.identifiers import OrganizationID
from tracecat.mcp import extensions
from tracecat.mcp import middleware as mcp_middleware
from tracecat.mcp.middleware import (
    MCP_TOOL_ENTITLEMENT_META_KEY,
    MCPEntitlementListMiddleware,
    MCPErrorHandlingMiddleware,
)
from tracecat.tiers import defaults as tier_defaults
from tracecat.tiers.enums import Entitlement
from tracecat.tiers.exceptions import DefaultTierNotConfiguredError


@contextlib.asynccontextmanager
async def _dummy_auth_session() -> AsyncIterator[object]:
    yield object()


def _make_server() -> FastMCP:
    server = FastMCP("entitlement-list-test", on_duplicate="error")
    server.add_middleware(
        MCPErrorHandlingMiddleware(include_traceback=False, transform_errors=True)
    )
    server.add_middleware(MCPEntitlementListMiddleware())

    @server.tool()
    async def public_first() -> str:
        return "first"

    @server.tool(
        meta={MCP_TOOL_ENTITLEMENT_META_KEY: Entitlement.TRIGGER_TARGETS.value}
    )
    async def gated_alpha() -> str:
        raise ToolError("Entitlement required: trigger_targets")

    @server.tool()
    async def public_middle() -> str:
        return "middle"

    @server.tool(
        meta={MCP_TOOL_ENTITLEMENT_META_KEY: Entitlement.TRIGGER_TARGETS.value}
    )
    async def gated_beta() -> str:
        return "beta"

    @server.tool()
    async def public_last() -> str:
        return "last"

    return server


def test_live_mcp_server_registers_entitlement_list_middleware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.mcp import auth as mcp_auth

    monkeypatch.setattr(mcp_auth, "create_mcp_auth", lambda: None)
    from tracecat.mcp.server import mcp as live_mcp_server

    assert any(
        isinstance(m, MCPEntitlementListMiddleware) for m in live_mcp_server.middleware
    )


@pytest.mark.anyio
async def test_entitled_caller_sees_gated_tools_with_one_lookup_per_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    org_id = uuid.uuid4()
    lookups: list[OrganizationID] = []

    async def _workspaces() -> list[dict[str, str]]:
        return [
            {
                "id": str(uuid.uuid4()),
                "name": "ws-1",
                "org_id": str(org_id),
                "org_slug": "org-a",
            },
            {
                "id": str(uuid.uuid4()),
                "name": "ws-2",
                "org_id": str(org_id),
                "org_slug": "org-a",
            },
        ]

    async def _org_entitlements(
        _session: object, checked_org_id: OrganizationID
    ) -> frozenset[str]:
        lookups.append(checked_org_id)
        return frozenset({Entitlement.TRIGGER_TARGETS.value})

    monkeypatch.setattr(mcp_middleware, "list_workspaces_for_request", _workspaces)
    monkeypatch.setattr(
        mcp_middleware, "get_async_session_auth_context_manager", _dummy_auth_session
    )
    monkeypatch.setattr(
        mcp_middleware, "get_org_enabled_entitlements", _org_entitlements
    )

    server = _make_server()
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]

    assert names == [
        "public_first",
        "gated_alpha",
        "public_middle",
        "gated_beta",
        "public_last",
    ]
    assert lookups == [org_id]


@pytest.mark.anyio
async def test_unentitled_caller_hides_gated_tools_preserves_order_and_call_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    org_id = uuid.uuid4()
    lookups: list[OrganizationID] = []

    async def _workspaces() -> list[dict[str, str]]:
        return [
            {
                "id": str(uuid.uuid4()),
                "name": "ws-1",
                "org_id": str(org_id),
                "org_slug": "org-a",
            }
        ]

    async def _org_entitlements(
        _session: object, checked_org_id: OrganizationID
    ) -> frozenset[str]:
        lookups.append(checked_org_id)
        return frozenset()

    monkeypatch.setattr(mcp_middleware, "list_workspaces_for_request", _workspaces)
    monkeypatch.setattr(
        mcp_middleware, "get_async_session_auth_context_manager", _dummy_auth_session
    )
    monkeypatch.setattr(
        mcp_middleware, "get_org_enabled_entitlements", _org_entitlements
    )

    server = _make_server()
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]
        assert names == ["public_first", "public_middle", "public_last"]
        assert lookups == [org_id]

        with pytest.raises(ToolError, match="trigger_targets"):
            await client.call_tool("gated_alpha", {})


@pytest.mark.anyio
async def test_multi_org_caller_with_one_entitled_org_sees_gated_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    org_without = uuid.uuid4()
    org_with = uuid.uuid4()
    lookups: list[OrganizationID] = []

    async def _workspaces() -> list[dict[str, str]]:
        return [
            {
                "id": str(uuid.uuid4()),
                "name": "ws-a",
                "org_id": str(org_without),
                "org_slug": "org-a",
            },
            {
                "id": str(uuid.uuid4()),
                "name": "ws-b1",
                "org_id": str(org_with),
                "org_slug": "org-b",
            },
            {
                "id": str(uuid.uuid4()),
                "name": "ws-b2",
                "org_id": str(org_with),
                "org_slug": "org-b",
            },
        ]

    async def _org_entitlements(
        _session: object, checked_org_id: OrganizationID
    ) -> frozenset[str]:
        lookups.append(checked_org_id)
        if checked_org_id == org_with:
            return frozenset({Entitlement.TRIGGER_TARGETS.value})
        return frozenset()

    monkeypatch.setattr(mcp_middleware, "list_workspaces_for_request", _workspaces)
    monkeypatch.setattr(
        mcp_middleware, "get_async_session_auth_context_manager", _dummy_auth_session
    )
    monkeypatch.setattr(
        mcp_middleware, "get_org_enabled_entitlements", _org_entitlements
    )

    server = _make_server()
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]

    assert names == [
        "public_first",
        "gated_alpha",
        "public_middle",
        "gated_beta",
        "public_last",
    ]
    assert lookups == [org_without, org_with]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure_mode",
    ["workspace_error", "db_error", "missing_default_tier", "no_workspaces"],
)
async def test_lookup_error_or_unclear_caller_hides_gated_tools(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    org_id = uuid.uuid4()

    async def _workspaces() -> list[dict[str, str]]:
        if failure_mode == "workspace_error":
            raise ValueError("Authentication required")
        if failure_mode == "no_workspaces":
            return []
        return [
            {
                "id": str(uuid.uuid4()),
                "name": "ws-1",
                "org_id": str(org_id),
                "org_slug": "org-a",
            }
        ]

    async def _org_entitlements(
        _session: object, _checked_org_id: OrganizationID
    ) -> frozenset[str]:
        if failure_mode == "missing_default_tier":
            raise DefaultTierNotConfiguredError
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(mcp_middleware, "list_workspaces_for_request", _workspaces)
    monkeypatch.setattr(
        mcp_middleware, "get_async_session_auth_context_manager", _dummy_auth_session
    )
    monkeypatch.setattr(
        mcp_middleware, "get_org_enabled_entitlements", _org_entitlements
    )

    server = _make_server()
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]

    assert names == ["public_first", "public_middle", "public_last"]


@pytest.mark.anyio
async def test_unknown_entitlement_metadata_fails_closed_even_for_entitled_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    server = _make_server()

    @server.tool(meta={MCP_TOOL_ENTITLEMENT_META_KEY: "not_a_real_entitlement"})
    async def bogus_entitlement_tool() -> str:
        return "hidden"

    org_id = uuid.uuid4()

    async def _workspaces() -> list[dict[str, str]]:
        return [
            {
                "id": str(uuid.uuid4()),
                "name": "ws-1",
                "org_id": str(org_id),
                "org_slug": "org-a",
            }
        ]

    async def _org_entitlements(
        _session: object, _checked_org_id: OrganizationID
    ) -> frozenset[str]:
        return frozenset({Entitlement.TRIGGER_TARGETS.value})

    monkeypatch.setattr(mcp_middleware, "list_workspaces_for_request", _workspaces)
    monkeypatch.setattr(
        mcp_middleware, "get_async_session_auth_context_manager", _dummy_auth_session
    )
    monkeypatch.setattr(
        mcp_middleware, "get_org_enabled_entitlements", _org_entitlements
    )

    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]

    assert "bogus_entitlement_tool" not in names
    assert names == [
        "public_first",
        "gated_alpha",
        "public_middle",
        "gated_beta",
        "public_last",
    ]


@pytest.mark.anyio
async def test_extension_tool_meta_survives_load_mcp_extensions_and_is_filtered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)

    def _register(staging: FastMCP) -> None:
        @staging.tool(
            meta={MCP_TOOL_ENTITLEMENT_META_KEY: Entitlement.TRIGGER_TARGETS.value}
        )
        async def ext_gated_tool() -> str:
            return "ok"

    monkeypatch.setattr(
        extensions,
        "entry_points",
        Mock(
            return_value=[
                SimpleNamespace(name="sample_ext", load=Mock(return_value=_register))
            ]
        ),
    )
    server = FastMCP("ext-meta-test", on_duplicate="error")
    server.add_middleware(MCPEntitlementListMiddleware())

    @server.tool()
    async def builtin_tool() -> str:
        return "builtin"

    assert extensions.load_mcp_extensions(server) == ("sample_ext",)

    org_id = uuid.uuid4()

    async def _workspaces() -> list[dict[str, str]]:
        return [
            {
                "id": str(uuid.uuid4()),
                "name": "ws-1",
                "org_id": str(org_id),
                "org_slug": "org-a",
            }
        ]

    entitled = False

    async def _org_entitlements(
        _session: object, _checked_org_id: OrganizationID
    ) -> frozenset[str]:
        return (
            frozenset({Entitlement.TRIGGER_TARGETS.value}) if entitled else frozenset()
        )

    monkeypatch.setattr(mcp_middleware, "list_workspaces_for_request", _workspaces)
    monkeypatch.setattr(
        mcp_middleware, "get_async_session_auth_context_manager", _dummy_auth_session
    )
    monkeypatch.setattr(
        mcp_middleware, "get_org_enabled_entitlements", _org_entitlements
    )

    async with Client(server) as client:
        assert [t.name for t in await client.list_tools()] == ["builtin_tool"]
        entitled = True
        assert [t.name for t in await client.list_tools()] == [
            "builtin_tool",
            "ext_gated_tool",
        ]


@pytest.mark.anyio
async def test_single_tenant_uses_default_entitlements_without_db_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    workspace_mock = Mock(side_effect=AssertionError("should not be called"))
    monkeypatch.setattr(mcp_middleware, "list_workspaces_for_request", workspace_mock)

    server = _make_server()
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]

    expected_gated = bool(tier_defaults.DEFAULT_ENTITLEMENTS.trigger_targets)
    assert ("gated_alpha" in names) is expected_gated
    assert ("gated_beta" in names) is expected_gated
    assert [n for n in names if n.startswith("public_")] == [
        "public_first",
        "public_middle",
        "public_last",
    ]
    workspace_mock.assert_not_called()
