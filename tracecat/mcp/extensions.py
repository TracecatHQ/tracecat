"""Discover and load installed MCP server extensions.

Installed packages can register additional MCP tools by declaring entry points
in the ``tracecat.mcp_extensions`` group::

    [project.entry-points."tracecat.mcp_extensions"]
    my_extension = "my_package.mcp:register_tools"

Each entry point must resolve to a synchronous callable
``(server: FastMCP) -> None`` that registers tools via ``@server.tool()`` or
``server.add_tool(...)``.

Guarantees and trust boundary:
    Tools added through this seam inherit Tracecat's ``FastMCP`` bearer-token
    authentication and middleware pipeline (rate limiting, input size limits,
    audit context, timeouts, error handling, and logging). Each entry point is
    staged on a fresh ``FastMCP`` instance before its tools are copied onto the
    target server, so load or registration errors are isolated, partial
    registrations are never committed, and tools registered through the passed
    handle cannot shadow built-in or earlier extension tools (Tracecat's live
    ``FastMCP`` server also uses ``on_duplicate="error"``).

    Staging is not a security sandbox: installed extensions run in-process as
    trusted Python code and can still import ``tracecat.mcp.server`` directly.
    Per-tool workspace/organization authorization and RBAC scope checks remain
    the extension author's responsibility (matching built-in tools): call
    ``resolve_workspace_tool_role(workspace_id, *required_scopes)`` (or
    ``tracecat.mcp.auth.resolve_org_role_for_request(organization_id)`` for
    org-scoped tools) and enforce scopes via ``resolve_workspace_tool_role``,
    ``tracecat.authz.controls.check_scopes``, or a ``BaseService`` method
    decorated with ``@require_scope(...)``, converting ``ValueError`` and
    ``ScopeDeniedError`` into ``fastmcp.exceptions.ToolError``.
"""

from __future__ import annotations

import inspect
import re
import uuid
from importlib.metadata import EntryPoint, entry_points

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


def _is_sync_registrar(obj: object) -> bool:
    """Return True when ``obj`` is a synchronous callable registrar (not a class)."""
    return (
        callable(obj)
        and not isinstance(obj, type)
        and not inspect.iscoroutinefunction(obj)
        and not inspect.iscoroutinefunction(type(obj).__call__)
    )


def _server_tool_names(server: FastMCP) -> set[str]:
    """Return the set of tool names currently registered on ``server``."""
    return {
        component.name
        for component in server.local_provider._components.values()
        if isinstance(component, Tool)
    }


def _stage_extension_tools(
    entry: EntryPoint,
    server: FastMCP,
) -> list[Tool] | None:
    """Load, validate, and stage one extension's tools; return None if skipped."""
    try:
        registrar = entry.load()
    except (Exception, SystemExit):
        logger.exception("Failed to load MCP extension", extension=entry.name)
        return None

    if not _is_sync_registrar(registrar):
        logger.error(
            "Skipping MCP extension that does not expose a synchronous registrar callable",
            extension=entry.name,
        )
        return None

    staging = FastMCP(f"tracecat-mcp-extension:{entry.name}", on_duplicate="error")
    try:
        result = registrar(staging)
    except (Exception, SystemExit):
        logger.exception(
            "MCP extension failed during registration", extension=entry.name
        )
        return None

    if result is not None:
        if inspect.iscoroutine(result):
            result.close()
        logger.error(
            "Skipping MCP extension registrar that returned a non-None value",
            extension=entry.name,
            return_type=type(result).__name__,
        )
        return None

    if (
        staging._transforms
        or staging.local_provider._transforms
        or len(staging.providers) != 1
    ):
        logger.error(
            "Skipping MCP extension that registered unsupported transforms or providers",
            extension=entry.name,
        )
        return None

    staged_components = list(staging.local_provider._components.values())
    if any(not isinstance(component, Tool) for component in staged_components):
        logger.error(
            "Skipping MCP extension that registered unsupported non-tool components",
            extension=entry.name,
        )
        return None

    staged_tools = [
        component for component in staged_components if isinstance(component, Tool)
    ]
    staged_names = [tool.name for tool in staged_tools]
    if len(set(staged_names)) != len(staged_names):
        logger.error(
            "Skipping MCP extension with duplicate tool names",
            extension=entry.name,
        )
        return None

    collisions = sorted(_server_tool_names(server).intersection(staged_names))
    if collisions:
        logger.error(
            "Skipping MCP extension with colliding tool names",
            extension=entry.name,
            tools=collisions,
        )
        return None

    return staged_tools


def load_mcp_extensions(server: FastMCP) -> tuple[str, ...]:
    """Discover and register tools from ``tracecat.mcp_extensions`` entry points.

    Each entry point is loaded into a staging ``FastMCP`` instance before its
    tools are added to ``server``. Load failures, invalid entry points,
    registration errors (including ``SystemExit``), non-tool components,
    transforms or extra providers, and tool-name collisions with built-in or
    earlier extension tools are logged and skipped so a broken extension never
    prevents startup or leaves partial registrations behind.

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

        staged_tools = _stage_extension_tools(entry, server)
        if staged_tools is None:
            continue

        added_keys: list[str] = []
        try:
            for tool in staged_tools:
                server.add_tool(tool)
                added_keys.append(tool.key)
        except ValueError:
            for key in added_keys:
                server.local_provider._components.pop(key, None)
            logger.exception(
                "Skipping MCP extension that failed to register tools on server",
                extension=entry.name,
            )
            continue

        loaded.append(entry.name)
        logger.info(
            "Loaded MCP extension",
            extension=entry.name,
            tools=[tool.name for tool in staged_tools],
        )

    return tuple(loaded)
