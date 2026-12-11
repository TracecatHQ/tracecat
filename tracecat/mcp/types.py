"""Internal domain types for Tracecat's MCP server."""

from __future__ import annotations

from typing import TypedDict


class WorkspaceListItem(TypedDict):
    """Workspace metadata returned by MCP workspace-listing helpers."""

    id: str
    name: str
    org_id: str
    org_slug: str
