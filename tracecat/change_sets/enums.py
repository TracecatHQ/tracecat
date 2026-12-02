"""Enums for change sets: who made a change, and how it arrived."""

from enum import StrEnum


class ChangeActorType(StrEnum):
    """What made a change: the nearest thing that chose the new value."""

    USER = "user"
    """A person in the Tracecat app."""
    AGENT = "agent"
    """A Tracecat agent session, through one of its tool calls."""
    EXTERNAL_AGENT = "external_agent"
    """An external MCP client (for example Claude Desktop) acting as a user."""
    WORKFLOW = "workflow"
    """A workflow action."""
    SERVICE_ACCOUNT = "service_account"
    """A script or integration using a service account API key."""
    SYSTEM = "system"
    """Tracecat itself, for example an internal service."""
    UNKNOWN = "unknown"
    """Read-only: a change recorded before change sets existed, with no user."""


class ChangeChannel(StrEnum):
    """How a change reached Tracecat."""

    UI = "ui"
    """A signed-in user session."""
    API = "api"
    """A service account API key."""
    MCP = "mcp"
    """Tracecat's MCP server, from an external MCP client."""
    WORKFLOW_ACTION = "workflow_action"
    """An action in a workflow run, through the executor."""
    AGENT_TOOL = "agent_tool"
    """An agent's tool call, through the executor."""
    INTERNAL = "internal"
    """Tracecat's own services."""
