"""Workflow-safe types for agent resource bindings and their tool grants.

Kept free of DB and runtime imports so tokens, workflow payloads and API
schemas can share them.
"""

from __future__ import annotations

import uuid
from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class ResourceKind(StrEnum):
    """Kind of workspace resource an agent can be bound to."""

    TABLE = "table"
    CASE = "case"


class ResourceAccess(StrEnum):
    """Access an agent has to a bound resource. Write includes read."""

    READ = "read"
    WRITE = "write"


class ResourceBinding(BaseModel):
    """One resource an agent may use, by ID, with its access level."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ResourceKind
    resource_id: uuid.UUID
    access: ResourceAccess


class ResourceToolGrant(BaseModel):
    """Signed authority for one generated resource tool.

    The trusted MCP server reads the resource only from ``resource_id``; the
    tool name is a lookup key and is never parsed.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ResourceKind
    resource_id: uuid.UUID
    operation: str


class ResourceToolLabel(BaseModel):
    """How the chat names a generated resource tool. Display only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ResourceKind
    operation: str
    display_name: str
    """The resource's name, e.g. a table name or ``CASE-0042``; never free text."""


def merge_resource_bindings(
    *groups: list[ResourceBinding] | None,
) -> list[ResourceBinding]:
    """Union bindings, keeping the widest access per resource, in first-seen order."""
    merged: dict[tuple[ResourceKind, uuid.UUID], ResourceBinding] = {}
    for group in groups:
        for binding in group or ():
            key = (binding.kind, binding.resource_id)
            current = merged.get(key)
            if current is None or binding.access == ResourceAccess.WRITE:
                merged[key] = binding
    return list(merged.values())
