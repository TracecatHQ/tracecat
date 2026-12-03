"""Enums for change sets."""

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
