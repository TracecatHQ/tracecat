"""Registry of resource kinds agents can be bound to."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.resources.case import CaseResourceKind
from tracecat.agent.resources.spec import ResourceKindSpec
from tracecat.agent.resources.table import TableResourceKind
from tracecat.agent.resources.types import ResourceKind
from tracecat.identifiers import WorkspaceID

RESOURCE_KINDS: Mapping[ResourceKind, ResourceKindSpec[Any]] = {
    spec.kind: spec for spec in (TableResourceKind(), CaseResourceKind())
}

type LoadedResources = dict[tuple[ResourceKind, uuid.UUID], Any]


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
