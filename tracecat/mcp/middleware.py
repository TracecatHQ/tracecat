"""Custom MCP server middleware for input validation and timeouts."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from typing import Any

import mcp.types as mt
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import OAuthProvider
from fastmcp.server.dependencies import get_access_token, get_http_request
from fastmcp.server.middleware.error_handling import ErrorHandlingMiddleware
from fastmcp.server.middleware.logging import LoggingMiddleware
from fastmcp.server.middleware.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.middleware.rate_limiting import (
    RateLimitError,
    RateLimitingMiddleware,
)
from fastmcp.tools import ToolResult

from tracecat.contexts import ctx_request_audit
from tracecat.logger import logger
from tracecat.mcp.access.service import record_mcp_client_connection
from tracecat.mcp.auth import get_email_claim, get_token_identity
from tracecat.mcp.config import (
    TRACECAT_MCP__MAX_INPUT_SIZE_BYTES,
    TRACECAT_MCP__TOOL_TIMEOUT_SECONDS,
)
from tracecat.mcp.personal_access_tokens.constants import MCP_PAT_CLIENT_ID_PREFIX
from tracecat.middleware.request import build_request_audit_context


class MCPErrorHandlingMiddleware(ErrorHandlingMiddleware):
    """Turn unexpected errors into MCP errors; pass tool refusals through.

    A ``ToolError`` is a tool's own answer to the caller, such as a refused
    request, and its message is written for them. The base class would wrap
    it as "Internal error: ...". Passed through, the MCP server returns it as
    a tool error with the message as is. It is logged at WARNING, not ERROR:
    it is an expected answer, not a server fault. Error counts and the error
    callback stay the base class's.
    """

    # Overrides the base class's hook, which ``on_message`` calls for every
    # error it catches before transforming it.
    def _log_error(self, error: Exception, context: MiddlewareContext) -> None:
        if not isinstance(error, ToolError):
            super()._log_error(error, context)
            return
        error_type = type(error).__name__
        method = context.method or "unknown"
        error_key = f"{error_type}:{method}"
        self.error_counts[error_key] = self.error_counts.get(error_key, 0) + 1
        self.logger.warning(f"Error in {method}: {error_type}: {error!s}")
        if self.error_callback:
            try:
                self.error_callback(error, context)
            except Exception as callback_error:
                self.logger.error(f"Error in error callback: {callback_error}")

    # Overrides the base class's hook, which ``on_message`` calls for every
    # error it catches.
    def _transform_error(
        self, error: Exception, context: MiddlewareContext
    ) -> Exception:
        if isinstance(error, ToolError):
            return error
        return super()._transform_error(error, context)


class MCPLoggingMiddleware(LoggingMiddleware):
    """Log tool calls as the base class does, but a refusal at WARNING.

    The base class logs every failed call's ``request_error`` at ERROR. A
    ``ToolError`` is an expected answer to the caller, so it is logged at
    WARNING; any other error stays at ERROR.
    """

    async def on_message(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
    ) -> Any:
        if self.methods and context.method not in self.methods:
            return await call_next(context)
        self._log_message(self._create_before_message(context))
        start_time = time.perf_counter()
        try:
            result = await call_next(context)
        except Exception as e:
            level = logging.WARNING if isinstance(e, ToolError) else logging.ERROR
            self._log_message(self._create_error_message(context, start_time, e), level)
            raise
        self._log_message(self._create_after_message(context, start_time))
        return result


class ToolRefusalLogFilter(logging.Filter):
    """Log FastMCP's own record of a tool's ``ToolError`` at WARNING.

    FastMCP logs an error a tool raises inside the call, before any
    middleware sees it, at the error's ``log_level`` (ERROR by default). The
    filter runs inside FastMCP's ``except`` block, so the exception being
    handled is the tool's: a ``ToolError`` is an expected answer and is
    lowered to WARNING; any other exception keeps its level. Add this to
    FastMCP's server logger.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.ERROR and isinstance(sys.exception(), ToolError):
            record.levelno = logging.WARNING
            record.levelname = logging.getLevelName(logging.WARNING)
        return True


class MCPInputSizeLimitMiddleware(Middleware):
    """Reject tool calls where any string argument exceeds a byte-size limit.

    Prevents abuse via oversized YAML/JSON payloads sent as tool arguments.
    """

    def __init__(self, max_bytes: int = TRACECAT_MCP__MAX_INPUT_SIZE_BYTES) -> None:
        self.max_bytes = max_bytes

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        arguments = context.message.arguments
        if arguments:
            for key, value in arguments.items():
                if isinstance(value, str):
                    size = len(value.encode("utf-8"))
                    if size > self.max_bytes:
                        logger.warning(
                            "Tool call argument exceeds size limit",
                            tool=context.message.name,
                            argument=key,
                            size_bytes=size,
                            max_bytes=self.max_bytes,
                        )
                        raise ToolError(
                            f"Argument '{key}' exceeds maximum size "
                            f"({size} bytes > {self.max_bytes} bytes)"
                        )
        return await call_next(context)


class MCPRequestAuditMiddleware(Middleware):
    """Attribute audit events from tool calls with the client's IP and user agent."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            audit_context = build_request_audit_context(get_http_request())
        except Exception:
            # Non-HTTP transport: no request attribution available.
            return await call_next(context)
        token = ctx_request_audit.set(audit_context)
        try:
            return await call_next(context)
        finally:
            ctx_request_audit.reset(token)


class MCPTimeoutMiddleware(Middleware):
    """Wrap tool execution in an asyncio timeout.

    Raises ToolError if a tool call exceeds the configured timeout.
    """

    def __init__(
        self, timeout_seconds: int = TRACECAT_MCP__TOOL_TIMEOUT_SECONDS
    ) -> None:
        self.timeout_seconds = timeout_seconds

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            return await asyncio.wait_for(
                call_next(context), timeout=self.timeout_seconds
            )
        except TimeoutError:
            logger.warning(
                "Tool call timed out",
                tool=context.message.name,
                timeout_seconds=self.timeout_seconds,
            )
            raise ToolError(
                f"Tool '{context.message.name}' timed out "
                f"after {self.timeout_seconds} seconds"
            ) from None


class MCPClientConnectionMiddleware(Middleware):
    """Record which user, MCP client and IP address connected on initialize.

    Recording never blocks the MCP session: failures are logged and ignored.
    """

    async def on_initialize(
        self,
        context: MiddlewareContext[mt.InitializeRequest],
        call_next: CallNext[mt.InitializeRequest, mt.InitializeResult | None],
    ) -> mt.InitializeResult | None:
        result = await call_next(context)
        try:
            await self._record(context)
        except Exception as exc:
            logger.warning("Failed to record MCP client connection", error=str(exc))
        return result

    async def _record(self, context: MiddlewareContext[mt.InitializeRequest]) -> None:
        identity = get_token_identity()
        if not identity.client_id:
            return
        client_info = context.message.params.clientInfo
        audit_context = build_request_audit_context(get_http_request())
        await record_mcp_client_connection(
            client_id=identity.client_id,
            email=identity.email,
            claimed_org_ids=identity.organization_ids,
            oauth_client_name=await _resolve_oauth_client_name(
                context, identity.client_id
            ),
            client_name=client_info.name,
            client_version=client_info.version,
            user_agent=audit_context.raw_user_agent,
            ip_address=audit_context.client_ip,
        )


async def _resolve_oauth_client_name(
    context: MiddlewareContext[mt.InitializeRequest], client_id: str
) -> str | None:
    """Look up the registered name of the OAuth client behind the access token."""
    if client_id.startswith(MCP_PAT_CLIENT_ID_PREFIX):
        return None
    fastmcp_context = context.fastmcp_context
    if fastmcp_context is None or (auth := fastmcp_context.fastmcp.auth) is None:
        return None
    if not isinstance(auth, OAuthProvider):
        return None
    client = await auth.get_client(client_id)
    return client.client_name if client is not None else None


def get_mcp_client_id(context: MiddlewareContext) -> str:  # type: ignore[type-arg]
    """Return the rate-limit bucket key for the caller of an MCP request.

    Signed-in callers (OAuth or personal access token) are keyed by their email,
    then by the token's subject, then by its client ID. Only requests without an
    access token share the ``anonymous`` bucket.
    """
    _ = context
    access_token = get_access_token()
    if access_token is None:
        return "anonymous"
    if email := get_email_claim(access_token.claims):
        return email
    claims = access_token.claims
    for raw in (
        claims.get("sub"),
        claims.get("client_id"),
        claims.get("azp"),
        access_token.client_id,
    ):
        if isinstance(raw, str) and (client_id := raw.strip()):
            return client_id
    return "anonymous"


class MCPRateLimitingMiddleware(RateLimitingMiddleware):
    """Per-caller token bucket that logs which caller it refused."""

    def __init__(self, *, max_requests_per_second: float, burst_capacity: int) -> None:
        super().__init__(
            max_requests_per_second=max_requests_per_second,
            burst_capacity=burst_capacity,
            get_client_id=get_mcp_client_id,
        )

    async def on_request(
        self,
        context: MiddlewareContext,  # type: ignore[type-arg]
        call_next: CallNext,  # type: ignore[type-arg]
    ) -> Any:
        client_id = get_mcp_client_id(context)
        if not await self.limiters[client_id].consume():
            logger.warning(
                "MCP request refused by rate limit",
                client_id=client_id,
                method=context.method,
            )
            raise RateLimitError(f"Rate limit exceeded for client: {client_id}")
        return await call_next(context)
