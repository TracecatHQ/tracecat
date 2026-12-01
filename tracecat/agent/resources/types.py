"""Workflow-safe types for agent resource bindings and their tool grants.

Kept free of DB and runtime imports so tokens, workflow payloads and API
schemas can share them.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict

from tracecat.agent.resources.enums import ResourceAccess, ResourceKind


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


def merge_resource_bindings(
    *groups: Sequence[ResourceBinding] | None,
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


@dataclass(frozen=True, slots=True)
class ResourceOperation:
    """One tool a kind generates for a bound resource."""

    name: str
    access: ResourceAccess
    action: str
    summary: str
    arguments: type[BaseModel]
    """Argument model; a loaded resource may narrow it."""
    fixed_args: Mapping[str, Any] = field(default_factory=dict)
    """Action arguments the model never sets."""


@dataclass(frozen=True, slots=True, kw_only=True)
class LoadedResource:
    """A bound resource as its tools present it."""

    name: str
    """Shown in the UI and slugged into tool names."""
    description: str
    """Sentence naming the resource for tool descriptions."""
    pinned_value: str
    """Value of the kind's ``pinned_arg``, read at call time."""

    def arguments(self, operation: ResourceOperation) -> type[BaseModel]:
        """Argument model for one of this resource's operations."""
        return operation.arguments


@dataclass(frozen=True, slots=True)
class SkillReference:
    """One resource a skill declares, as written in ``metadata.resources``."""

    key: str
    access: ResourceAccess


@dataclass(frozen=True, slots=True)
class ResourceToolCall:
    """A resource tool call resolved to its registry action and pinned args."""

    action: str
    args: dict[str, Any]
