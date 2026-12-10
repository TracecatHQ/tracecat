"""Discover and load installed MCP server extensions.

Installed packages can register additional MCP tools by declaring entry points
in the ``tracecat.mcp_extensions`` group::

    [project.entry-points."tracecat.mcp_extensions"]
    my_extension = "my_package.mcp:register_tools"

Each entry point must resolve to a callable ``(server: FastMCP) -> None`` that
registers tools via ``@server.tool()`` or ``server.add_tool(...)``.

Auth and scoping requirements for extension tools:
    Tools added through this seam are registered on Tracecat's ``FastMCP``
    server, so they automatically inherit the server's bearer-token auth
    (OAuth / MCP personal access tokens) and middleware pipeline (rate
    limiting, input size limits, audit context, timeouts, error handling, and
    logging). Each extension registers against a dedicated staging ``FastMCP``
    instance before its tools are copied onto the live server; for extensions
    that register through the passed handle, this prevents accidental built-in
    tool shadowing, partial registrations on failure, and handle-level auth or
    middleware mutations. Installed extensions still run in-process as trusted
    Python code.

    Per-tool workspace/organization authorization and RBAC scope checks cannot
    be enforced generically at registration time because each tool defines its
    own resource parameters and required scopes. Every extension tool MUST:

    1. Resolve the caller's role from the active MCP token via
       ``resolve_workspace_tool_role(workspace_id, *required_scopes)`` (or
       ``tracecat.mcp.auth.resolve_org_role_for_request(organization_id)`` for
       org-scoped tools), converting ``ValueError`` into
       ``fastmcp.exceptions.ToolError``.
    2. Enforce RBAC scopes via ``resolve_workspace_tool_role`` /
       ``tracecat.authz.controls.check_scopes(role, ...)`` or by delegating to
       a ``BaseService`` method decorated with ``@require_scope(...)`` using
       ``Service.with_session(role=role)``, converting ``ScopeDeniedError``
       into ``ToolError``.
"""

from __future__ import annotations

import inspect
import re
import uuid
from collections.abc import Callable
from importlib.metadata import entry_points

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools.base import Tool

from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes
from tracecat.exceptions import ScopeDeniedError
from tracecat.logger import logger
from tracecat.mcp.auth import resolve_role_for_request

MCP_EXTENSION_ENTRY_POINT_GROUP = "tracecat.mcp_extensions"
_EXTENSION_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,49}")

type McpExtensionRegistrar = Callable[[FastMCP], None]


async def resolve_workspace_tool_role(
    workspace_id: uuid.UUID | str,
    *required_scopes: str,
) -> tuple[uuid.UUID, Role]:
    """Resolve the MCP caller's workspace role and enforce required scopes.

    Shared helper for extension tools so workspace membership, token scoping,
    and RBAC scope enforcement match built-in tools and raise ``ToolError``
    on failure.

    Args:
        workspace_id: Target workspace UUID (or UUID string).
        *required_scopes: Optional RBAC scopes the caller must hold.

    Returns:
        Tuple of parsed workspace UUID and resolved ``Role``.

    Raises:
        ToolError: If ``workspace_id`` is invalid, authentication/membership
            fails, or any required scope is missing.
    """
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


def _registered_tools(server: FastMCP) -> list[Tool]:
    """Return all Tool components currently registered on a FastMCP server."""
    return [
        component
        for component in server.local_provider._components.values()
        if isinstance(component, Tool)
    ]


def load_mcp_extensions(server: FastMCP) -> tuple[str, ...]:
    """Discover and register tools from ``tracecat.mcp_extensions`` entry points.

    Each entry point is loaded into an isolated staging ``FastMCP`` instance
    before its tools are added to ``server``. Load failures, invalid entry
    points, registration errors, non-tool components, and tool-name collisions
    with built-in or earlier extension tools are logged and skipped so a broken
    extension never stops the server or leaves partial registrations behind.

    Args:
        server: Target ``FastMCP`` server (after built-in tools are registered).

    Returns:
        Tuple of entry-point names that loaded cleanly, in sorted order.
    """
    installed = sorted(
        entry_points(group=MCP_EXTENSION_ENTRY_POINT_GROUP), key=lambda ep: ep.name
    )
    if not installed:
        return ()

    existing_tool_names = {tool.name for tool in _registered_tools(server)}
    seen_entry_names: set[str] = set()
    loaded: list[str] = []

    for entry in installed:
        if not _EXTENSION_NAME_RE.fullmatch(entry.name):
            logger.error(
                "Skipping MCP extension with invalid identifier",
                extension=entry.name,
            )
            continue
        if entry.name in seen_entry_names:
            logger.error(
                "Skipping duplicate MCP extension entry point",
                extension=entry.name,
            )
            continue
        seen_entry_names.add(entry.name)

        try:
            registrar = entry.load()
        except Exception:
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
        except Exception:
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

        staged_components = list(staging.local_provider._components.values())
        non_tools = [c for c in staged_components if not isinstance(c, Tool)]
        if non_tools:
            logger.error(
                "Skipping MCP extension that registered unsupported non-tool components",
                extension=entry.name,
                component_count=len(non_tools),
            )
            continue

        staged_tools = [c for c in staged_components if isinstance(c, Tool)]
        staged_names = [tool.name for tool in staged_tools]
        if len(set(staged_names)) != len(staged_names):
            logger.error(
                "Skipping MCP extension with duplicate tool names",
                extension=entry.name,
            )
            continue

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
            existing_tool_names.add(tool.name)
        loaded.append(entry.name)

    return tuple(loaded)
