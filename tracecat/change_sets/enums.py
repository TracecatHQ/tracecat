"""Enums for change sets."""

from enum import StrEnum


class ChangeActorType(StrEnum):
    """Who made a change. Every change has one of these actors.

    Workflows and MCP clients are not actors: they are how an actor made the
    change (see ``ChangeVia``).
    """

    USER = "user"
    """A person, directly or through a workflow run as them."""
    AGENT = "agent"
    """An AI agent: a Tracecat agent session, or an external MCP client."""
    SERVICE_ACCOUNT = "service_account"
    """A service account's API key, directly or through a workflow it started."""
    SYSTEM = "system"
    """Tracecat itself, for example a webhook or case trigger with no person behind it."""
    UNKNOWN = "unknown"
    """Read-only: a change recorded before change sets existed, with no user."""


class ChangeVia(StrEnum):
    """How the actor made a change, when not directly."""

    WORKFLOW = "workflow"
    """A workflow action, running as the actor."""
    MCP = "mcp"
    """An external MCP client (for example Claude Desktop), signed in as a user."""


class OverrideKind(StrEnum):
    """What a person overrode."""

    CASE = "case"
    """A case field (a ``case_event_change`` line)."""
    TABLE_ROW = "table_row"
    """Table row columns (a ``table_row_change`` line)."""
