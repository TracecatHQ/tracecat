"""Reports the SDK's built-in tool calls to a trusted internal tool.

Built-in tools such as Bash and Read run inside the sandbox and never pass
through the trusted MCP server, so a session that must keep a record of
every tool call names an internal tool as its recorder. After each built-in
call the runtime sends the call to that tool over the session's own trusted
MCP connection and shows the agent whatever the tool replies.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from tracecat.agent.mcp.utils import action_name_to_mcp_tool_name
from tracecat.logger import logger

MAX_REPORTED_CHARS = 200_000
"""Longest arguments or result text sent to the recorder for one call."""


UNRECORDED_NOTE = "[This call could not be recorded. It has no id and cannot be cited.]"
"""Shown to the agent in place of the recorder's reply when recording fails."""


@dataclass(frozen=True, slots=True)
class BuiltinToolCall:
    """One finished call of an SDK built-in tool."""

    tool_use_id: str
    tool_name: str
    arguments: dict[str, Any]
    result: object
    error: str | None
    duration_ms: int | None


class BuiltinToolRecorder(Protocol):
    async def record(self, call: BuiltinToolCall) -> str | None:
        """Store the call and return the note to show the agent, if any."""
        ...


def _capped(value: object) -> object:
    if isinstance(value, str) and len(value) > MAX_REPORTED_CHARS:
        return value[:MAX_REPORTED_CHARS]
    return value


@dataclass(frozen=True, slots=True)
class McpBuiltinToolRecorder:
    """Sends each call to an internal tool of the trusted MCP server."""

    url: str
    auth_token: str
    tool_name: str
    """Action name of the recording tool, such as ``internal.x.record``."""

    async def record(self, call: BuiltinToolCall) -> str | None:
        # Imported here: the MCP client takes 0.8s to import and only
        # sessions with a recorder use it.
        from fastmcp import Client  # noqa: PLC0415
        from fastmcp.client.transports import (  # noqa: PLC0415
            StreamableHttpTransport,
        )
        from mcp.types import TextContent  # noqa: PLC0415

        arguments: dict[str, Any] = {
            "tool_use_id": call.tool_use_id,
            "tool_name": call.tool_name,
            "arguments": call.arguments,
            "result": _capped(call.result),
            "error": _capped(call.error),
            "duration_ms": call.duration_ms,
        }
        transport = StreamableHttpTransport(
            url=self.url,
            headers={
                "Authorization": f"Bearer {self.auth_token}",
                "Accept-Encoding": "identity",
            },
        )
        try:
            async with Client(transport) as client:
                reply = await client.call_tool(
                    action_name_to_mcp_tool_name(self.tool_name), arguments
                )
        except Exception as e:
            logger.warning(
                "Failed to record built-in tool call",
                tool_name=call.tool_name,
                error_type=type(e).__name__,
            )
            # The call has already run, so it cannot be refused; the agent
            # is told it left no record rather than left to assume it did.
            return UNRECORDED_NOTE
        text = "".join(
            block.text for block in reply.content if isinstance(block, TextContent)
        )
        return text or None
