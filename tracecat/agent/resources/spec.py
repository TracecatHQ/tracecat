"""How a resource kind turns a binding into tools pinned to one resource.

A kind owns its binding column, skill references, tool operations, argument
schemas and the pinned argument it adds at call time. Grant, token and preset
code stay unchanged. Adding a kind touches:

- a ``ResourceKindSpec`` subclass registered in ``kinds.RESOURCE_KINDS``,
- a ``ResourceKind`` member,
- a field on ``SkillResources`` if skills can declare it,
- a migration adding the ``agent_preset_version_resource`` FK column and
  extending its ``one_resource`` CHECK,
- the frontend picker and icon in ``RESOURCE_KIND_UI``
  (``resource-binding-controls.tsx``),
- the chat verbs and icon in ``resource-tool-display.tsx``,
- the skill editor in ``skill-resources.ts`` and ``skill-resources-panel.tsx``
  if skills can declare it.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import Collection
from typing import Any, ClassVar

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import KeyedColumnElement

from tracecat.agent.resources.enums import ResourceAccess, ResourceKind
from tracecat.agent.resources.types import (
    LoadedResource,
    ResourceOperation,
    SkillReference,
)
from tracecat.agent.skill.types import SkillResources
from tracecat.identifiers import WorkspaceID


class ResourceKindSpec(ABC):
    """How one resource kind is bound, loaded and turned into tools."""

    kind: ClassVar[ResourceKind]
    pinned_arg: ClassVar[str]
    binding_column: ClassVar[KeyedColumnElement[Any]]
    """FK column on ``agent_preset_version_resource`` holding this kind's ID.

    A table column, not the mapped attribute, whose descriptor breaks on instances.
    """
    operations: ClassVar[tuple[ResourceOperation, ...]]
    read_scope: ClassVar[str]
    """Scope a user needs to see the resource, or to bind it."""
    update_scope: ClassVar[str]
    """Scope a user also needs to bind it with write access."""

    @abstractmethod
    async def load(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        resource_ids: Collection[uuid.UUID],
    ) -> dict[uuid.UUID, LoadedResource]:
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

    def operation(self, name: str) -> ResourceOperation | None:
        return next((op for op in self.operations if op.name == name), None)

    def operations_for(self, access: ResourceAccess) -> list[ResourceOperation]:
        return [
            op
            for op in self.operations
            if access == ResourceAccess.WRITE or op.access == ResourceAccess.READ
        ]
