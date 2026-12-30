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
from starlette.requests import Request

from tracecat import config
from tracecat.contexts import ctx_request_audit
from tracecat.identifiers import OrganizationID
from tracecat.mcp import extensions
from tracecat.mcp import middleware as mcp_middleware
from tracecat.mcp.auth import MCPTokenIdentity
from tracecat.mcp.middleware import (
    MCP_TOOL_ENTITLEMENT_META_KEY,
    MCPEntitlementListMiddleware,
    MCPErrorHandlingMiddleware,
    MCPRequestAuditMiddleware,
)
from tracecat.tiers.enums import Entitlement
from tracecat.tiers.exceptions import DefaultTierNotConfiguredError


@contextlib.asynccontextmanager
async def _dummy_auth_session() -> AsyncIterator[object]:
    yield object()


def _make_server(*, entitled_state: dict[str, bool] | None = None) -> FastMCP:
    state = entitled_state if entitled_state is not None else {"enabled": False}
    server = FastMCP("entitlement-list-test", on_duplicate="error")
    server.add_middleware(MCPRequestAuditMiddleware())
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
        if not state["enabled"]:
            raise ToolError("Entitlement required: trigger_targets")
        return "alpha"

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

    async def _orgs() -> list[OrganizationID]:
        return [org_id, org_id]

    async def _org_entitlements(
        _session: object, checked_org_id: OrganizationID
    ) -> frozenset[str]:
        lookups.append(checked_org_id)
        return frozenset({Entitlement.TRIGGER_TARGETS.value})

    monkeypatch.setattr(mcp_middleware, "list_organization_ids_for_request", _orgs)
    monkeypatch.setattr(
        mcp_middleware, "get_async_session_auth_context_manager", _dummy_auth_session
    )
    monkeypatch.setattr(
        mcp_middleware, "get_org_enabled_entitlements", _org_entitlements
    )

    server = _make_server(entitled_state={"enabled": True})
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]
        call_result = await client.call_tool("gated_alpha", {})

    assert names == [
        "public_first",
        "gated_alpha",
        "public_middle",
        "gated_beta",
        "public_last",
    ]
    assert lookups == [org_id]
    assert call_result.data == "alpha"


@pytest.mark.anyio
async def test_unentitled_caller_hides_gated_tools_preserves_order_and_call_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    org_id = uuid.uuid4()
    lookups: list[OrganizationID] = []
    entitled_state = {"enabled": False}

    async def _orgs() -> list[OrganizationID]:
        return [org_id]

    async def _org_entitlements(
        _session: object, checked_org_id: OrganizationID
    ) -> frozenset[str]:
        lookups.append(checked_org_id)
        return (
            frozenset({Entitlement.TRIGGER_TARGETS.value})
            if entitled_state["enabled"]
            else frozenset()
        )

    monkeypatch.setattr(mcp_middleware, "list_organization_ids_for_request", _orgs)
    monkeypatch.setattr(
        mcp_middleware, "get_async_session_auth_context_manager", _dummy_auth_session
    )
    monkeypatch.setattr(
        mcp_middleware, "get_org_enabled_entitlements", _org_entitlements
    )

    server = _make_server(entitled_state=entitled_state)
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]
        assert names == ["public_first", "public_middle", "public_last"]
        assert lookups == [org_id]

        with pytest.raises(ToolError, match="trigger_targets"):
            await client.call_tool("gated_alpha", {})

        entitled_state["enabled"] = True
        assert (await client.call_tool("gated_alpha", {})).data == "alpha"


@pytest.mark.anyio
async def test_multi_org_caller_with_one_entitled_org_sees_gated_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    org_without = uuid.uuid4()
    org_with = uuid.uuid4()
    lookups: list[OrganizationID] = []

    async def _orgs() -> list[OrganizationID]:
        return [org_without, org_with, org_with]

    async def _org_entitlements(
        _session: object, checked_org_id: OrganizationID
    ) -> frozenset[str]:
        lookups.append(checked_org_id)
        if checked_org_id == org_with:
            return frozenset({Entitlement.TRIGGER_TARGETS.value})
        return frozenset()

    monkeypatch.setattr(mcp_middleware, "list_organization_ids_for_request", _orgs)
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
    [
        "org_lookup_error",
        "db_error",
        "missing_default_tier",
        "missing_default_tier_multi_org",
        "no_orgs",
    ],
)
async def test_lookup_error_or_unclear_caller_hides_gated_tools(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    org_first = uuid.uuid4()
    org_second = uuid.uuid4()

    async def _orgs() -> list[OrganizationID]:
        if failure_mode == "org_lookup_error":
            raise ValueError("Authentication required")
        if failure_mode == "no_orgs":
            return []
        if failure_mode == "missing_default_tier_multi_org":
            return [org_first, org_second]
        return [org_first]

    async def _org_entitlements(
        _session: object, checked_org_id: OrganizationID
    ) -> frozenset[str]:
        if failure_mode in ("missing_default_tier", "missing_default_tier_multi_org"):
            if checked_org_id == org_first:
                raise DefaultTierNotConfiguredError
            return frozenset({Entitlement.TRIGGER_TARGETS.value})
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(mcp_middleware, "list_organization_ids_for_request", _orgs)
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
@pytest.mark.parametrize("bad_meta_value", ["not_a_real_entitlement", None, 123])
async def test_invalid_or_null_entitlement_metadata_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    bad_meta_value: object,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    server = _make_server()

    @server.tool(meta={MCP_TOOL_ENTITLEMENT_META_KEY: bad_meta_value})
    async def bogus_entitlement_tool() -> str:
        return "hidden"

    org_id = uuid.uuid4()

    async def _orgs() -> list[OrganizationID]:
        return [org_id]

    async def _org_entitlements(
        _session: object, _checked_org_id: OrganizationID
    ) -> frozenset[str]:
        return frozenset({Entitlement.TRIGGER_TARGETS.value})

    monkeypatch.setattr(mcp_middleware, "list_organization_ids_for_request", _orgs)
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
async def test_list_tools_populates_request_audit_context_for_ip_allowlists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    org_id = uuid.uuid4()
    observed_ips: list[str | None] = []

    http_request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [],
            "client": ("203.0.113.42", 54321),
        }
    )

    async def _orgs() -> list[OrganizationID]:
        audit = ctx_request_audit.get()
        observed_ips.append(audit.client_ip if audit is not None else None)
        return [org_id] if observed_ips[-1] == "203.0.113.42" else []

    async def _org_entitlements(
        _session: object, _checked_org_id: OrganizationID
    ) -> frozenset[str]:
        return frozenset({Entitlement.TRIGGER_TARGETS.value})

    monkeypatch.setattr(mcp_middleware, "get_http_request", lambda: http_request)
    monkeypatch.setattr(mcp_middleware, "list_organization_ids_for_request", _orgs)
    monkeypatch.setattr(
        mcp_middleware, "get_async_session_auth_context_manager", _dummy_auth_session
    )
    monkeypatch.setattr(
        mcp_middleware, "get_org_enabled_entitlements", _org_entitlements
    )

    server = _make_server()
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]

    assert observed_ips == ["203.0.113.42"]
    assert "gated_alpha" in names
    assert "gated_beta" in names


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
    entitled = False

    async def _orgs() -> list[OrganizationID]:
        return [org_id]

    async def _org_entitlements(
        _session: object, _checked_org_id: OrganizationID
    ) -> frozenset[str]:
        return (
            frozenset({Entitlement.TRIGGER_TARGETS.value}) if entitled else frozenset()
        )

    monkeypatch.setattr(mcp_middleware, "list_organization_ids_for_request", _orgs)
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
async def test_single_tenant_validates_caller_identity_before_returning_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    org_mock = Mock(
        side_effect=AssertionError("should not query orgs in single-tenant")
    )
    monkeypatch.setattr(mcp_middleware, "list_organization_ids_for_request", org_mock)

    server = _make_server()

    @server.tool(
        meta={MCP_TOOL_ENTITLEMENT_META_KEY: Entitlement.CUSTOM_REGISTRY.value}
    )
    async def default_enabled_tool() -> str:
        return "custom-registry"

    # Unclear caller (no user_id) fails closed even for default-enabled entitlements.
    monkeypatch.setattr(
        mcp_middleware,
        "get_token_identity",
        lambda: MCPTokenIdentity(client_id="client", user_id=None),
    )
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]
    assert names == ["public_first", "public_middle", "public_last"]

    # Authenticated caller sees default-enabled (custom_registry) and hides default-disabled (trigger_targets).
    monkeypatch.setattr(
        mcp_middleware,
        "get_token_identity",
        lambda: MCPTokenIdentity(client_id="client", user_id=uuid.uuid4()),
    )
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]
    assert names == [
        "public_first",
        "public_middle",
        "public_last",
        "default_enabled_tool",
    ]
    org_mock.assert_not_called()
