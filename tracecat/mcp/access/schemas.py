"""Schemas for the MCP access review API."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import Field

from tracecat.core.schemas import Schema
from tracecat.identifiers import UserID
from tracecat.mcp.access.types import MCPCredentialType
from tracecat.mcp.personal_access_tokens.schemas import MCPPersonalAccessTokenRead


class MCPClientConnectionRead(Schema):
    """One user, MCP client and IP address combination."""

    id: UUID
    credential_type: MCPCredentialType
    credential_id: str
    credential_name: str | None = None
    client_name: str | None = None
    client_version: str | None = None
    ip_address: str | None = None
    first_seen_at: datetime
    last_seen_at: datetime


class MCPOAuthClientRead(Schema):
    """An OAuth client a user connected to the MCP server with."""

    client_id: str
    client_name: str | None = None
    first_seen_at: datetime
    last_seen_at: datetime
    is_active: bool


class MCPAccessUserRead(Schema):
    """MCP credentials and connections for one user."""

    user_id: UserID
    email: str
    is_active: bool
    last_connected_at: datetime | None = None
    tokens: list[MCPPersonalAccessTokenRead] = Field(default_factory=list)
    oauth_clients: list[MCPOAuthClientRead] = Field(default_factory=list)
    connections: list[MCPClientConnectionRead] = Field(default_factory=list)
