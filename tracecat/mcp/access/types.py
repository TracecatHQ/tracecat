"""Internal types for MCP access review."""

from __future__ import annotations

from enum import StrEnum

from tracecat.mcp.oidc.config import REFRESH_TOKEN_LIFETIME_SECONDS

MCP_ACCESS_ADMIN_SCOPE = "workspace:update"
"""Scope that lets a caller review and revoke other users' MCP access."""

OAUTH_CONNECTION_ACTIVE_SECONDS = REFRESH_TOKEN_LIFETIME_SECONDS
"""An OAuth client counts as active while its refresh token could still be valid."""

MAX_CONNECTIONS_PER_USER = 100


class MCPCredentialType(StrEnum):
    MCP_TOKEN = "mcp_token"
    OAUTH_CLIENT = "oauth_client"


class MCPAccessStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"
