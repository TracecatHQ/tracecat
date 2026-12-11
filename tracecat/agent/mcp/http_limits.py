"""Byte-capped httpx2 transport for user MCP HTTP/SSE clients.

A malicious user MCP server can OOM the in-process trusted server: the mcp SDK
calls ``response.aread()`` with no size limit and httpx2 auto-decompresses gzip.
This module forces identity encoding and enforces a hard per-response byte cap
at the transport layer, below httpx2's decode step.

The cap is per-response and is only safe because ``UserMCPClient`` opens a fresh
client per tool call (short-lived sessions). A long-lived client with a
persistent SSE stream would accumulate bytes across messages and break this
assumption.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx2

from tracecat.outbound import create_outbound_httpx2_client

MCP_MAX_RESPONSE_BYTES = 16 * 1024 * 1024


class MCPResponseTooLargeError(Exception):
    """Raised when a user MCP response exceeds the byte cap."""

    def __init__(self, limit: int, observed: int | None = None) -> None:
        self.limit = limit
        self.observed = observed
        detail = (
            f" (observed at least {observed} bytes)" if observed is not None else ""
        )
        super().__init__(f"MCP server response exceeded {limit} byte limit{detail}")


class _CountingByteStream(httpx2.AsyncByteStream):
    """Wrap a byte stream and abort once cumulative bytes exceed the cap."""

    def __init__(self, stream: httpx2.AsyncByteStream, limit: int) -> None:
        self._stream = stream
        self._limit = limit
        self._seen = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._stream:
            self._seen += len(chunk)
            if self._seen > self._limit:
                raise MCPResponseTooLargeError(self._limit, observed=self._seen)
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class BoundedResponseTransport(httpx2.AsyncBaseTransport):
    """Force identity encoding and cap response bytes on the wrapped transport."""

    def __init__(
        self,
        transport: httpx2.AsyncBaseTransport,
        limit: int = MCP_MAX_RESPONSE_BYTES,
    ) -> None:
        self._transport = transport
        self._limit = limit

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        # Identity encoding makes wire bytes == decoded bytes; a transport-level
        # cap cannot bound decoded size while httpx2 decodes above us.
        request.headers["accept-encoding"] = "identity"

        response = await self._transport.handle_async_request(request)

        content_length = response.headers.get("content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                declared = None
            if declared is not None and declared > self._limit:
                await response.aclose()
                raise MCPResponseTooLargeError(self._limit, observed=declared)

        # Server ignored our identity request; decoding would reopen the hole.
        encoding = response.headers.get("content-encoding")
        if encoding is not None and encoding.strip().lower() not in ("", "identity"):
            await response.aclose()
            raise MCPResponseTooLargeError(self._limit)

        # Async transport always yields an async stream; guard narrows the type.
        if isinstance(response.stream, httpx2.AsyncByteStream):
            response.stream = _CountingByteStream(response.stream, self._limit)
        return response

    async def aclose(self) -> None:
        await self._transport.aclose()


def create_bounded_mcp_http_client(
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    follow_redirects: bool = True,
    **kwargs: Any,
) -> httpx2.AsyncClient:
    """Create an httpx2 client mirroring MCP defaults with a bounded transport.

    Matches ``mcp.shared._httpx_utils.McpHttpClientFactory`` so fastmcp
    transports can install it via ``httpx_client_factory``. The extra
    ``follow_redirects`` keyword is accepted because fastmcp's HTTP transport
    passes it positionally-by-name to the factory. Additional keyword arguments
    are forwarded to ``httpx2.AsyncClient``.

    ``httpx2`` does not expose a public ``TypedDict`` for these constructor
    options. Keeping this passthrough typed as ``Any`` avoids coupling to
    private aliases while ``AsyncClient`` still validates the arguments.
    """
    if timeout is None:
        timeout = httpx2.Timeout(30.0, read=300.0)

    client = create_outbound_httpx2_client(
        follow_redirects=follow_redirects,
        timeout=timeout,
        headers=headers,
        auth=auth,
        **kwargs,
    )
    # The outbound factory forbids proxy/mount overrides. Compose the response
    # cap with its guarded transport, preserving DNS pinning beneath streaming.
    client._transport = BoundedResponseTransport(client._transport)
    return client
