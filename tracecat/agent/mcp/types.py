"""Internal helper types for the trusted agent MCP server."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict

from fastmcp.tools.base import Tool
from pydantic import JsonValue


@dataclass(frozen=True, slots=True)
class CachedToolCatalog:
    """Claim-free cached tool definitions keyed by a scope digest."""

    tools: tuple[Tool, ...]
    by_name: dict[str, Tool]
    expires_at: float


class ToolCacheUserMCPServerPayload(TypedDict):
    """Normalized user-MCP server entry included in the scope cache digest."""

    name: str
    id: str | None
    url: str | None
    transport: Literal["http", "sse"]
    timeout: int | None
    headers_digest: str


class ToolCacheKeyPayload(TypedDict):
    """Canonical scope-claim structure hashed for ``TokenScopedFastMCP._tool_cache``.

    ``registry_lock`` and ``resource_grants`` hold JSON-dumped Pydantic models
    (``dict[str, JsonValue]``) so future fields on those models automatically
    participate in the digest without manual field copying.
    """

    organization_id: str
    workspace_id: str
    allowed_actions: list[str]
    deferred_actions: list[str]
    allowed_internal_tools: list[str]
    always_load_actions: list[str]
    registry_lock: dict[str, JsonValue] | None
    resource_grants: dict[str, dict[str, JsonValue]]
    user_mcp_servers: list[ToolCacheUserMCPServerPayload]
