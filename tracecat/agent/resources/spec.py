"""How a resource kind turns a binding into tools pinned to one resource.

A kind owns its binding column, skill references, tool operations, argument
schemas and the pinned argument it adds at call time. Grant, token and preset
code stay unchanged. Adding a kind touches:

- a ``ResourceKindSpec`` subclass registered in ``kinds.RESOURCE_KINDS``,
- a ``ResourceKind`` member,
- a field on ``SkillResources`` if skills can declare it,
- a migration adding the ``agent_preset_version_resource`` FK column and
  extending its ``one_resource`` CHECK,
- the frontend kind config in ``agent-preset-resources-panel.tsx``.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import KeyedColumnElement

from tracecat.agent.resources.types import ResourceAccess, ResourceKind
from tracecat.agent.skill.types import SkillResources
from tracecat.identifiers import WorkspaceID


class ResourceToolErrorCode(StrEnum):
    RESOURCE_NOT_FOUND = "resource_not_found"
    UNKNOWN_OPERATION = "unknown_operation"
    UNSUPPORTED_COLUMN_TYPE = "unsupported_column_type"
    PINNED_ARGUMENT = "pinned_argument"
    INVALID_ARGUMENTS = "invalid_arguments"


class ResourceToolError(Exception):
    """A resource tool cannot be built or called."""

    def __init__(self, message: str, *, code: ResourceToolErrorCode) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ResourceOperation:
    """One tool a kind generates for a bound resource."""

    name: str
    access: ResourceAccess
    action: str
    summary: str
    arguments: type[BaseModel] | Callable[[Any], type[BaseModel]]
    """Argument model, or a builder narrowing it to one resource."""
    fixed_args: Mapping[str, Any] = field(default_factory=dict)
    """Action arguments the model never sets."""

    def resource_arguments(self, resource: Any) -> type[BaseModel]:
        if isinstance(self.arguments, type):
            return self.arguments
        return self.arguments(resource)


@dataclass(frozen=True, slots=True)
class SkillReference:
    """One resource a skill declares, as written in ``metadata.resources``."""

    key: str
    access: ResourceAccess


class ResourceKindSpec[R](ABC):
    """How one resource kind is loaded, named, described and pinned."""

    kind: ClassVar[ResourceKind]
    pinned_arg: ClassVar[str]
    binding_column: ClassVar[KeyedColumnElement[Any]]
    """FK column on ``agent_preset_version_resource`` holding this kind's ID.

    A table column, not the mapped attribute, whose descriptor breaks on instances.
    """
    operations: ClassVar[tuple[ResourceOperation, ...]]

    @abstractmethod
    async def load(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        resource_ids: Collection[uuid.UUID],
    ) -> dict[uuid.UUID, R]:
        """Load resources by ID, scoped to the workspace."""

    @abstractmethod
    def skill_references(self, resources: SkillResources) -> list[SkillReference]:
        """This kind's references in a skill's ``metadata.resources``."""

    @abstractmethod
    async def resolve_skill_references(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        keys: Collection[str],
    ) -> dict[str, uuid.UUID]:
        """Map reference keys to resource IDs; unresolved keys are omitted."""

    @abstractmethod
    def name(self, resource: R) -> str:
        """Name shown in the UI and used for tool names."""

    @abstractmethod
    async def names_for_slugs(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        slugs: Collection[str],
    ) -> dict[uuid.UUID, str]:
        """Names by ID of resources whose tool-name slug may be in ``slugs``.

        A superset is fine: callers keep only exact tool-name matches.
        """

    def describe(self, resource: R) -> str:
        """Sentence naming the resource for tool descriptions."""
        return f"{self.kind.value.capitalize()} {self.name(resource)}."

    def pinned_value(self, resource_id: uuid.UUID, resource: R) -> str:
        """Value of ``pinned_arg`` for the resource, read at call time."""
        del resource
        return str(resource_id)

    def operation(self, name: str) -> ResourceOperation | None:
        return next((op for op in self.operations if op.name == name), None)

    def operations_for(self, access: ResourceAccess) -> list[ResourceOperation]:
        return [
            op
            for op in self.operations
            if access == ResourceAccess.WRITE or op.access == ResourceAccess.READ
        ]
