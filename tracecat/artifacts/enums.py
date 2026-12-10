"""Leaf enum definitions for artifact card rendering.

Kept free of service and database imports so lightweight callers (such as
channel renderers and agent runtime types) can import these enums without
dragging in ``tracecat.cases.service`` or attachment validators.
"""

from enum import StrEnum

__all__ = ["ArtifactFieldColor", "ArtifactFieldKind"]


class ArtifactFieldKind(StrEnum):
    """What a field's value means, so each place can draw it natively."""

    STATUS = "status"
    SEVERITY = "severity"
    PRIORITY = "priority"
    TEXT = "text"
    # Seconds since the epoch.
    TIMESTAMP = "timestamp"
    TAGS = "tags"
    # A person's name as plain text, never a provider user ID.
    USER_TEXT = "user_text"


class ArtifactFieldColor(StrEnum):
    RED = "red"
    YELLOW = "yellow"
    GREEN = "green"
    BLUE = "blue"
    GRAY = "gray"
