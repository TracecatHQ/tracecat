"""Names, operations and approvals of generated resource tools.

Free of the trusted server and executor so preset services and token code
can import it.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass

from tracecat.agent.mcp.utils import (
    MCP_TOOL_NAME_RE,
    mcp_tool_name_to_action_name,
)
from tracecat.agent.resources.enums import ResourceKind
from tracecat.agent.resources.kinds import RESOURCE_KINDS
from tracecat.agent.resources.spec import ResourceKindSpec
from tracecat.agent.resources.types import (
    LoadedResource,
    ResourceBinding,
    ResourceOperation,
)
from tracecat.registry.constants import ReservedToolNamespace

_MCP_TOOL_NAME_MAX = 64
_ID_HASH_CHARS = 8
_LABEL_RE = re.compile(rf"[a-z0-9_]+_(?P<id_hash>[0-9a-f]{{{_ID_HASH_CHARS}}})")


def resource_label(spec: ResourceKindSpec, resource_id: uuid.UUID, name: str) -> str:
    """Tool-name label for a resource with this ID and display name."""
    # Slug keeps names readable; the ID hash keeps them unique after truncation.
    longest_operation = max(len(op.name) for op in spec.operations)
    fixed = len(f"{ReservedToolNamespace.RESOURCE}__{spec.kind}____")
    room = _MCP_TOOL_NAME_MAX - fixed - longest_operation - _ID_HASH_CHARS - 1
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower())
    slug = slug.strip("_")[:room].rstrip("_") or spec.kind.value
    return f"{slug}_{resource_id_hash(resource_id)}"


def resource_id_hash(resource_id: uuid.UUID) -> str:
    """Short hash of a resource ID that tool names carry."""
    return hashlib.sha256(resource_id.bytes).hexdigest()[:_ID_HASH_CHARS]


def resource_tool_name(label: str, kind: ResourceKind, operation: str) -> str:
    """Canonical dotted name for a generated tool."""
    mcp_name = f"{ReservedToolNamespace.RESOURCE}__{kind}__{label}__{operation}"
    if not MCP_TOOL_NAME_RE.fullmatch(mcp_name):
        raise ValueError(f"Resource tool name {mcp_name!r} is not a valid MCP name")
    return mcp_tool_name_to_action_name(mcp_name)


def resource_tool_names(
    binding: ResourceBinding, resource: LoadedResource
) -> dict[str, ResourceOperation]:
    """Tools a binding generates, by canonical name."""
    spec = RESOURCE_KINDS[binding.kind]
    label = resource_label(spec, binding.resource_id, resource.name)
    return {
        resource_tool_name(label, binding.kind, op.name): op
        for op in spec.operations_for(binding.access)
    }


@dataclass(frozen=True, slots=True)
class ResourceToolKey:
    """What a generated tool name identifies, minus the resource's name slug.

    Stays the same when the resource is renamed, so stored rules keep matching.
    """

    kind: ResourceKind
    id_hash: str
    operation: str


def resource_tool_key(name: str) -> ResourceToolKey | None:
    """Rename-safe key of a canonical resource tool name, or None for any other tool.

    Matching only: calls are authorized by their grant, never by the name.
    """
    match name.split("."):
        case [namespace, kind, label, operation] if (
            namespace == ReservedToolNamespace.RESOURCE
            and kind in RESOURCE_KINDS
            and RESOURCE_KINDS[ResourceKind(kind)].operation(operation) is not None
            and (match := _LABEL_RE.fullmatch(label))
        ):
            return ResourceToolKey(
                kind=ResourceKind(kind), id_hash=match["id_hash"], operation=operation
            )
        case _:
            return None
