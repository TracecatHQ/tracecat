"""Discover and load installed MCP server extensions.

Packages register tools via ``tracecat.mcp_extensions`` entry points::

    [project.entry-points."tracecat.mcp_extensions"]
    my_extension = "my_package.mcp:register_tools"

Each entry point must resolve to a synchronous callable
``(server: FastMCP) -> None`` registering tools via ``@server.tool()`` or
``server.add_tool(...)``.

Guarantees and trust boundary:
    Copied tools inherit Tracecat's ``FastMCP`` bearer-token auth and
    middleware pipeline. Staging each extension on a fresh ``FastMCP`` instance
    isolates load/registration failures, prevents partial registrations, and
    stops tools registered through the passed handle from shadowing built-in or
    earlier extension tools (the live server also uses ``on_duplicate="error"``,
    which blocks same-key overwrites only).

    Staging is not a security sandbox: extensions run in-process as trusted
    Python code and can still import ``tracecat.mcp.server``. Per-tool
    workspace/org authorization and RBAC scope checks remain the author's
    responsibility: call ``resolve_workspace_tool_role(workspace_id, *scopes)``
    (or ``tracecat.mcp.auth.resolve_org_role_for_request`` for org-scoped
    tools) and enforce scopes via ``resolve_workspace_tool_role``,
    ``tracecat.authz.controls.check_scopes``, or ``BaseService``
    ``@require_scope(...)``, converting ``ValueError`` / ``ScopeDeniedError``
    into ``fastmcp.exceptions.ToolError``. Tools that require an organization
    entitlement may declare ``meta={MCP_TOOL_ENTITLEMENT_META_KEY: <value>}``
    so ``MCPEntitlementListMiddleware`` hides them from ``tools/list`` when no
    accessible organization holds that entitlement.
"""

from __future__ import annotations

import inspect
import re
import uuid
from importlib.metadata import entry_points

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools.base import Tool

from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes
from tracecat.exceptions import ScopeDeniedError
from tracecat.logger import logger
from tracecat.mcp.auth import resolve_role_for_request
from tracecat.mcp.middleware import MCP_TOOL_ENTITLEMENT_META_KEY

MCP_EXTENSION_ENTRY_POINT_GROUP = "tracecat.mcp_extensions"
_EXTENSION_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,49}")

__all__ = [
    "MCP_EXTENSION_ENTRY_POINT_GROUP",
    "MCP_TOOL_ENTITLEMENT_META_KEY",
    "load_mcp_extensions",
    "resolve_workspace_tool_role",
]


async def resolve_workspace_tool_role(
    workspace_id: uuid.UUID | str,
    *required_scopes: str,
) -> tuple[uuid.UUID, Role]:
    """Resolve the MCP caller's workspace role and enforce required scopes."""
    if isinstance(workspace_id, str):
        try:
            parsed_workspace_id = uuid.UUID(workspace_id)
        except ValueError as exc:
            raise ToolError(f"Invalid workspace_id: {workspace_id}") from exc
    else:
        parsed_workspace_id = workspace_id

    try:
        role = await resolve_role_for_request(parsed_workspace_id)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc

    if required_scopes:
        try:
            check_scopes(role, *required_scopes)
        except ScopeDeniedError as exc:
            required = ", ".join(exc.required_scopes)
            raise ToolError(f"Missing required scope: {required}") from exc

    return parsed_workspace_id, role


def load_mcp_extensions(server: FastMCP) -> tuple[str, ...]:
    """Discover and register tools from ``tracecat.mcp_extensions`` entry points.

    Each entry point is staged on a fresh ``FastMCP`` instance before its tools
    are added to ``server``. Invalid entry points, load/registration errors
    (including ``SystemExit``), staging transforms, non-tool components, and
    tool-name collisions are logged and skipped.

    Returns:
        Tuple of entry-point names that loaded cleanly, in sorted order.
    """
    installed = sorted(
        entry_points(group=MCP_EXTENSION_ENTRY_POINT_GROUP), key=lambda ep: ep.name
    )
    if not installed:
        return ()

    seen_entry_names: set[str] = set()
    loaded: list[str] = []

    for entry in installed:
        if not _EXTENSION_NAME_RE.fullmatch(entry.name):
            logger.error(
                "Skipping MCP extension with invalid identifier", extension=entry.name
            )
            continue
        if entry.name in seen_entry_names:
            logger.error(
                "Skipping duplicate MCP extension entry point", extension=entry.name
            )
            continue
        seen_entry_names.add(entry.name)

        try:
            registrar = entry.load()
        except (Exception, SystemExit):
            logger.exception("Failed to load MCP extension", extension=entry.name)
            continue

        if (
            not callable(registrar)
            or isinstance(registrar, type)
            or inspect.iscoroutinefunction(registrar)
            or inspect.iscoroutinefunction(type(registrar).__call__)
        ):
            logger.error(
                "Skipping MCP extension that does not expose a synchronous registrar callable",
                extension=entry.name,
            )
            continue

        staging = FastMCP(f"tracecat-mcp-extension:{entry.name}", on_duplicate="error")
        try:
            result = registrar(staging)
        except (Exception, SystemExit):
            logger.exception(
                "MCP extension failed during registration", extension=entry.name
            )
            continue

        if result is not None:
            if inspect.iscoroutine(result):
                result.close()
            logger.error(
                "Skipping MCP extension registrar that returned a non-None value",
                extension=entry.name,
                return_type=type(result).__name__,
            )
            continue

        if staging._transforms or staging.local_provider._transforms:
            logger.error(
                "Skipping MCP extension that registered unsupported transforms",
                extension=entry.name,
            )
            continue

        staged_components = list(staging.local_provider._components.values())
        if any(not isinstance(c, Tool) for c in staged_components):
            logger.error(
                "Skipping MCP extension that registered unsupported non-tool components",
                extension=entry.name,
            )
            continue

        staged_tools = [c for c in staged_components if isinstance(c, Tool)]
        staged_names = [tool.name for tool in staged_tools]
        if len(set(staged_names)) != len(staged_names):
            logger.error(
                "Skipping MCP extension with duplicate tool names", extension=entry.name
            )
            continue

        existing_tool_names = {
            c.name
            for c in server.local_provider._components.values()
            if isinstance(c, Tool)
        }
        collisions = sorted(existing_tool_names.intersection(staged_names))
        if collisions:
            logger.error(
                "Skipping MCP extension with colliding tool names",
                extension=entry.name,
                tools=collisions,
            )
            continue

        for tool in staged_tools:
            server.add_tool(tool)
        loaded.append(entry.name)
        logger.info("Loaded MCP extension", extension=entry.name, tools=staged_names)

    return tuple(loaded)
