"""Registry of resource kinds agents can be bound to, and lookups across it."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Hashable, Iterable, Mapping, Sequence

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
    SkillReference,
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


async def resolve_skill_resources[OwnerT: Hashable](
    session: AsyncSession,
    workspace_id: WorkspaceID,
    resources: Mapping[OwnerT, SkillResources],
) -> tuple[
    list[tuple[OwnerT, ResourceBinding]], list[tuple[OwnerT, ResourceKind, str]]
]:
    """Resolve each owner's declared resources, one query per kind across owners.

    Returns:
        (owner, binding) pairs, unmerged, in kind then declaration order for
        each owner, and (owner, kind, reference key) for each reference naming
        no resource in the workspace.
    """
    bindings: list[tuple[OwnerT, ResourceBinding]] = []
    unresolved: list[tuple[OwnerT, ResourceKind, str]] = []
    for kind, spec in RESOURCE_KINDS.items():
        references: dict[OwnerT, list[SkillReference]] = {}
        for owner, owner_resources in resources.items():
            if declared := spec.skill_references(owner_resources):
                references[owner] = declared
        if not references:
            continue
        ids = await spec.resolve_skill_references(
            session,
            workspace_id,
            {
                reference.key
                for declared in references.values()
                for reference in declared
            },
        )
        for owner, declared in references.items():
            for reference in declared:
                if (resource_id := ids.get(reference.key)) is None:
                    unresolved.append((owner, kind, reference.key))
                else:
                    bindings.append(
                        (
                            owner,
                            ResourceBinding(
                                kind=kind,
                                resource_id=resource_id,
                                access=reference.access,
                            ),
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


def tools_running(
    grants: Mapping[str, ResourceToolGrant], actions: Collection[str]
) -> list[str]:
    """The pinned resource tools in ``grants`` that run one of ``actions``."""
    return sorted(
        name
        for name, grant in grants.items()
        if granted_operation(grant).action in actions
    )


def granted_actions(grants: Mapping[str, ResourceToolGrant]) -> set[str]:
    """Registry actions the grants run."""
    return {granted_operation(grant).action for grant in grants.values()}


def resource_tool_count(bindings: Sequence[ResourceBinding]) -> int:
    """How many tools the bindings generate."""
    return sum(len(RESOURCE_KINDS[b.kind].operations_for(b.access)) for b in bindings)
