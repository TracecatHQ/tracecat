"""Registry of resource kinds agents can be bound to, and lookups across it."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.resources.case import CaseResourceKind
from tracecat.agent.resources.enums import ResourceKind, ResourceToolErrorCode
from tracecat.agent.resources.exceptions import ResourceToolError
from tracecat.agent.resources.spec import ResourceKindSpec
from tracecat.agent.resources.table import TableResourceKind
from tracecat.agent.resources.types import (
    LoadedResource,
    ResourceBinding,
    ResourceOperation,
    ResourceToolGrant,
)
from tracecat.agent.skill.types import SkillResources
from tracecat.identifiers import WorkspaceID

RESOURCE_KINDS: Mapping[ResourceKind, ResourceKindSpec] = {
    spec.kind: spec for spec in (TableResourceKind(), CaseResourceKind())
}

type LoadedResources = dict[tuple[ResourceKind, uuid.UUID], LoadedResource]


async def load_resources(
    session: AsyncSession,
    workspace_id: WorkspaceID,
    keys: Iterable[tuple[ResourceKind, uuid.UUID]],
) -> LoadedResources:
    """Load resources by kind and ID, one query per kind; missing ones are omitted."""
    ids_by_kind: dict[ResourceKind, set[uuid.UUID]] = {}
    for kind, resource_id in keys:
        ids_by_kind.setdefault(kind, set()).add(resource_id)
    loaded: LoadedResources = {}
    for kind, ids in ids_by_kind.items():
        for resource_id, resource in (
            await RESOURCE_KINDS[kind].load(session, workspace_id, ids)
        ).items():
            loaded[(kind, resource_id)] = resource
    return loaded


async def resolve_skill_resources(
    session: AsyncSession,
    workspace_id: WorkspaceID,
    resources: SkillResources,
) -> tuple[list[ResourceBinding], list[tuple[ResourceKind, str]]]:
    """Resolve a skill's declared resources, one query per declared kind.

    Returns:
        Bindings in declaration order, unmerged, and (kind, reference key)
        for each reference naming no resource in the workspace.
    """
    bindings: list[ResourceBinding] = []
    unresolved: list[tuple[ResourceKind, str]] = []
    for kind, spec in RESOURCE_KINDS.items():
        if not (references := spec.skill_references(resources)):
            continue
        ids = await spec.resolve_skill_references(
            session, workspace_id, {reference.key for reference in references}
        )
        for reference in references:
            if (resource_id := ids.get(reference.key)) is None:
                unresolved.append((kind, reference.key))
            else:
                bindings.append(
                    ResourceBinding(
                        kind=kind, resource_id=resource_id, access=reference.access
                    )
                )
    return bindings, unresolved


def granted_operation(grant: ResourceToolGrant) -> ResourceOperation:
    """The operation a grant authorizes.

    Raises:
        ResourceToolError: If the kind has no such operation.
    """
    if operation := RESOURCE_KINDS[grant.kind].operation(grant.operation):
        return operation
    raise ResourceToolError(
        f"Unknown {grant.kind.value} operation '{grant.operation}'",
        code=ResourceToolErrorCode.UNKNOWN_OPERATION,
    )


def granted_actions(grants: Mapping[str, ResourceToolGrant]) -> set[str]:
    """Registry actions the grants run."""
    return {granted_operation(grant).action for grant in grants.values()}


def resource_tool_count(bindings: Sequence[ResourceBinding]) -> int:
    """How many tools the bindings generate."""
    return sum(len(RESOURCE_KINDS[b.kind].operations_for(b.access)) for b in bindings)
