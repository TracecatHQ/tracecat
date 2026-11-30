"""Map registry action failures in the trusted MCP server to tool errors."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

from fastmcp.exceptions import ToolError
from temporalio.exceptions import is_cancelled_exception

from tracecat.agent.mcp.executor import ActionExecutionError, ActionNotAllowedError
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    EntitlementRequired,
    ExecutionError,
)
from tracecat.logger import logger


@contextmanager
def action_tool_errors(action_name: str, claims: MCPTokenClaims) -> Iterator[None]:
    """Turn registry action failures into tool errors safe to show the model."""
    try:
        yield
    except (ActionExecutionError, ActionNotAllowedError) as e:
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
            error_type=type(e).__name__,
        )
        raise ToolError("Action execution failed") from None
