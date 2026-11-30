"""Readable chat labels for generated resource tool names."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.resources.kinds import RESOURCE_KINDS
from tracecat.agent.resources.names import (
    ResourceToolNameParts,
    parse_resource_tool_name,
    resource_label,
)
from tracecat.agent.resources.types import ResourceKind, ResourceToolLabel
from tracecat.identifiers import WorkspaceID


async def resource_tool_labels(
    session: AsyncSession,
    workspace_id: WorkspaceID,
    tool_names: Iterable[str],
) -> dict[str, ResourceToolLabel]:
    """Labels for resource tool names, keyed by tool name.

    A name gets a label only while its resource still generates that exact
    name, so the label shows the name the tool was built with. Other names,
    and resources since renamed or deleted, are left out.
    """
    parsed: dict[ResourceKind, dict[str, ResourceToolNameParts]] = {}
    for name in tool_names:
        if parts := parse_resource_tool_name(name):
            parsed.setdefault(parts.kind, {})[name] = parts
    labels: dict[str, ResourceToolLabel] = {}
    for kind, names in parsed.items():
        spec = RESOURCE_KINDS[kind]
        found = await spec.names_for_slugs(
            session, workspace_id, {parts.slug for parts in names.values()}
        )
        display_names = {
            resource_label(spec, resource_id, name): name
            for resource_id, name in found.items()
        }
        for tool_name, parts in names.items():
            if (display_name := display_names.get(parts.label)) is not None:
                labels[tool_name] = ResourceToolLabel(
                    kind=kind, operation=parts.operation, display_name=display_name
                )
    return labels
