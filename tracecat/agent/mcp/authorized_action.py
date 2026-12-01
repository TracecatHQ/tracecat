"""Run an authorized registry action for the trusted MCP server.

Kept apart from ``executor`` so it can map failures to FastMCP tool errors.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine
from typing import Any

from fastmcp.exceptions import ToolError
from temporalio.exceptions import is_cancelled_exception

from tracecat.agent.mcp.executor import (
    ActionExecutionError,
    execute_action,
)
from tracecat.agent.mcp.utils import safe_error_type
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    EntitlementRequired,
    ExecutionError,
)
from tracecat.logger import logger
from tracecat.registry.lock.types import RegistryLock


async def await_with_action_tool_errors[T](
    coro: Coroutine[Any, Any, T], action_name: str, claims: MCPTokenClaims
) -> T:
    """Await ``coro``, turning action failures into tool errors safe to show
    the model."""
    try:
        return await coro
    except ActionExecutionError as e:
        raise ToolError(str(e)) from e
    except ExecutionError as e:
        error_msg = e.info.message if e.info else str(e)
        logger.warning(
            "Action execution error",
            action_name=action_name,
            workspace_id=str(claims.workspace_id),
            error_type=e.info.type if e.info else "unknown",
            error=error_msg,
        )
        raise ToolError(error_msg) from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except BuiltinRegistryHasNoSelectionError as e:
        raise ToolError(str(e)) from e
    except ToolError:
        raise
    except Exception as e:
        if is_cancelled_exception(e):
            # FastMCP treats ordinary exceptions as tool failures. Preserve a
            # remote Temporal cancellation as request cancellation instead.
            raise asyncio.CancelledError() from e
        logger.error(
            "Action execution failed",
            action_name=action_name,
            workspace_id=str(claims.workspace_id),
            error_type=safe_error_type(e),
        )
    # Raised after the handler so the original is not kept as __context__.
    raise ToolError("Action execution failed")


async def run_authorized_action(
    action_name: str,
    args: dict[str, Any],
    claims: MCPTokenClaims,
    registry_lock: RegistryLock,
    *,
    tool_name: str | None = None,
    tool_call_id: str | None = None,
    tunnel: str | None = None,
) -> str:
    """Run an action the caller has already authorized and return JSON text.

    Args:
        action_name: Registry action to run.
        args: Action arguments.
        claims: The calling token's claims.
        registry_lock: Lock that must bind the action.
        tool_name: Name the model called, for errors. Defaults to the action.
        tool_call_id: Model tool call ID, for correlation.
        tunnel: Tool tunnel for the action, if any.

    Raises:
        ToolError: If the registry lock does not bind the action, or the
            action fails.
    """
    if action_name not in registry_lock.actions:
        # The token's compile-time lock is the scope; fail closed.
        raise ToolError(f"Tool '{tool_name or action_name}' not bound in registry lock")
    result = await await_with_action_tool_errors(
        execute_action(
            action_name,
            args,
            claims,
            registry_lock,
            tool_call_id=tool_call_id,
            tunnel=tunnel,
        ),
        action_name,
        claims,
    )
    return json.dumps(result, default=str)
