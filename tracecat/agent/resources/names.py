"""Names, operations and approvals of generated resource tools.

Executor- and MCP-free so preset services and token code can import it.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tracecat.agent.mcp.utils import (
    MCP_TOOL_NAME_RE,
    ReservedToolNamespace,
    mcp_tool_name_to_action_name,
)
from tracecat.agent.resources.kinds import RESOURCE_KINDS
from tracecat.agent.resources.spec import (
    ResourceKindSpec,
    ResourceOperation,
    ResourceToolError,
    ResourceToolErrorCode,
)
from tracecat.agent.resources.types import (
    ResourceBinding,
    ResourceKind,
    ResourceToolGrant,
)

_MCP_TOOL_NAME_MAX = 64
_ID_HASH_CHARS = 8
_LABEL_RE = re.compile(rf"(?P<slug>[a-z0-9_]+)_[0-9a-f]{{{_ID_HASH_CHARS}}}")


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


def resource_label(
    spec: ResourceKindSpec[Any], resource_id: uuid.UUID, name: str
) -> str:
    """Tool-name label for a resource with this ID and display name."""
    # Slug keeps names readable; the ID hash keeps them unique after truncation.
    longest_operation = max(len(op.name) for op in spec.operations)
    fixed = len(f"{ReservedToolNamespace.RESOURCE}__{spec.kind}____")
    room = _MCP_TOOL_NAME_MAX - fixed - longest_operation - _ID_HASH_CHARS - 1
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower())
    slug = slug.strip("_")[:room].rstrip("_") or spec.kind.value
    digest = hashlib.sha256(resource_id.bytes).hexdigest()[:_ID_HASH_CHARS]
    return f"{slug}_{digest}"


def resource_tool_name(label: str, kind: ResourceKind, operation: str) -> str:
    """Canonical dotted name for a generated tool."""
    mcp_name = f"{ReservedToolNamespace.RESOURCE}__{kind}__{label}__{operation}"
    if not MCP_TOOL_NAME_RE.fullmatch(mcp_name):
        raise ValueError(f"Resource tool name {mcp_name!r} is not a valid MCP name")
    return mcp_tool_name_to_action_name(mcp_name)


def resource_tool_names(
    binding: ResourceBinding, resource: Any
) -> dict[str, ResourceOperation]:
    """Tools a binding generates, by canonical name."""
    spec = RESOURCE_KINDS[binding.kind]
    label = resource_label(spec, binding.resource_id, spec.name(resource))
    return {
        resource_tool_name(label, binding.kind, op.name): op
        for op in spec.operations_for(binding.access)
    }


@dataclass(frozen=True, slots=True)
class ResourceToolNameParts:
    """A generated tool name split into its parts."""

    kind: ResourceKind
    label: str
    operation: str
    slug: str
    """The label without its ID hash suffix."""


def parse_resource_tool_name(name: str) -> ResourceToolNameParts | None:
    """Split a canonical resource tool name, or None for any other tool.

    Display only: calls are authorized by their grant, never by the name.
    """
    match name.split("."):
        case [namespace, kind, label, operation] if (
            namespace == ReservedToolNamespace.RESOURCE
            and kind in RESOURCE_KINDS
            and RESOURCE_KINDS[ResourceKind(kind)].operation(operation) is not None
            and (match := _LABEL_RE.fullmatch(label))
        ):
            return ResourceToolNameParts(
                kind=ResourceKind(kind),
                label=label,
                operation=operation,
                slug=match["slug"],
            )
        case _:
            return None


def resource_tool_count(bindings: Sequence[ResourceBinding]) -> int:
    """How many tools the bindings generate."""
    return sum(len(RESOURCE_KINDS[b.kind].operations_for(b.access)) for b in bindings)


def granted_actions(grants: Mapping[str, ResourceToolGrant]) -> set[str]:
    """Registry actions the grants run."""
    return {granted_operation(grant).action for grant in grants.values()}


def resource_tool_approvals(
    grants: Mapping[str, ResourceToolGrant],
    approvals: Mapping[str, bool],
    approval_defaults: Collection[str],
) -> dict[str, bool]:
    """Approval rules for resource tools.

    A tool's own rule wins, then its action's rule, then the action's registry
    default (``approval_defaults`` lists actions that require approval).
    """
    rules: dict[str, bool] = {}
    for name, grant in grants.items():
        action = granted_operation(grant).action
        if name in approvals:
            rules[name] = approvals[name]
        elif action in approvals:
            rules[name] = approvals[action]
        elif action in approval_defaults:
            rules[name] = True
    return rules
