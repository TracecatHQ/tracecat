"""Build, describe and run the tools generated for bound resources."""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from tracecat.agent.common.types import MCPToolDefinition
from tracecat.agent.mcp.action_errors import action_tool_errors
from tracecat.agent.mcp.executor import build_role_from_claims, execute_granted_action
from tracecat.agent.mcp.utils import (
    action_name_to_mcp_tool_name,
    sanitize_tool_description,
)
from tracecat.agent.resources.kinds import RESOURCE_KINDS
from tracecat.agent.resources.names import granted_operation, resource_tool_names
from tracecat.agent.resources.spec import ResourceToolError, ResourceToolErrorCode
from tracecat.agent.resources.types import (
    ResourceBinding,
    ResourceKind,
    ResourceToolGrant,
)
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session_context_manager
from tracecat.identifiers import WorkspaceID
from tracecat.logger import logger

type _Loaded = dict[tuple[ResourceKind, uuid.UUID], Any]


async def _load(
    workspace_id: WorkspaceID, keys: Sequence[tuple[ResourceKind, uuid.UUID]]
) -> _Loaded:
    loaded: _Loaded = {}
    async with get_async_session_context_manager() as session:
        for kind, spec in RESOURCE_KINDS.items():
            if ids := {resource_id for k, resource_id in keys if k == kind}:
                for resource_id, resource in (
                    await spec.load(session, workspace_id, ids)
                ).items():
                    loaded[(kind, resource_id)] = resource
    return loaded


def _describe(
    grants: Mapping[str, ResourceToolGrant], loaded: _Loaded
) -> dict[str, MCPToolDefinition]:
    # A resource deleted since the grant was minted drops its tools.
    definitions: dict[str, MCPToolDefinition] = {}
    for name, grant in grants.items():
        resource = loaded.get((grant.kind, grant.resource_id))
        if resource is None:
            continue
        operation = granted_operation(grant)
        description = (
            f"{operation.summary}. {RESOURCE_KINDS[grant.kind].describe(resource)}"
        )
        definitions[name] = MCPToolDefinition(
            name=name,
            description=sanitize_tool_description(description),
            parameters_json_schema=operation.resource_arguments(
                resource
            ).model_json_schema(),
        )
    return definitions


@dataclass(frozen=True, slots=True)
class ResourceToolBuild:
    grants: dict[str, ResourceToolGrant]
    definitions: dict[str, MCPToolDefinition]
    """Derived from ``grants``, exactly as the trusted server lists them."""


async def build_resource_tools(
    bindings: Sequence[ResourceBinding], *, workspace_id: WorkspaceID
) -> ResourceToolBuild:
    """Mint grants for an agent's bound resources and describe their tools.

    Raises:
        ResourceToolError: If a bound resource is not in the workspace.
    """
    loaded = await _load(workspace_id, [(b.kind, b.resource_id) for b in bindings])
    grants: dict[str, ResourceToolGrant] = {}
    for binding in bindings:
        resource = loaded.get((binding.kind, binding.resource_id))
        if resource is None:
            raise ResourceToolError(
                f"Bound {binding.kind.value} {binding.resource_id} was not found "
                "in this workspace",
                code=ResourceToolErrorCode.RESOURCE_NOT_FOUND,
            )
        for name, operation in resource_tool_names(binding, resource).items():
            grants[name] = ResourceToolGrant(
                kind=binding.kind,
                resource_id=binding.resource_id,
                operation=operation.name,
            )
    return ResourceToolBuild(grants=grants, definitions=_describe(grants, loaded))


async def list_resource_tools(claims: MCPTokenClaims) -> list[MCPToolDefinition]:
    """Granted tools whose resource still exists, under their MCP names."""
    if not claims.resource_grants:
        return []
    grants = claims.resource_grants
    loaded = await _load(
        claims.workspace_id, [(g.kind, g.resource_id) for g in grants.values()]
    )
    return [
        dataclasses.replace(definition, name=action_name_to_mcp_tool_name(name))
        for name, definition in _describe(grants, loaded).items()
    ]


async def resource_tool_call_args(
    grant: ResourceToolGrant,
    args: Mapping[str, Any],
    *,
    workspace_id: WorkspaceID,
) -> dict[str, Any]:
    """Validate model arguments and add the grant's pinned resource argument.

    Raises:
        ResourceToolError: If the operation is unknown, the model supplies the
            pinned argument or unknown arguments, or the resource is gone.
    """
    operation = granted_operation(grant)
    spec = RESOURCE_KINDS[grant.kind]
    if spec.pinned_arg in args:
        raise ResourceToolError(
            f"Argument '{spec.pinned_arg}' is fixed by the tool and cannot be set",
            code=ResourceToolErrorCode.PINNED_ARGUMENT,
        )
    loaded = await _load(workspace_id, [(grant.kind, grant.resource_id)])
    resource = loaded.get((grant.kind, grant.resource_id))
    if resource is None:
        raise ResourceToolError(
            f"Bound {grant.kind.value} no longer exists",
            code=ResourceToolErrorCode.RESOURCE_NOT_FOUND,
        )
    try:
        validated = operation.resource_arguments(resource).model_validate(dict(args))
    except ValidationError as e:
        raise ResourceToolError(
            f"Invalid arguments: {e}", code=ResourceToolErrorCode.INVALID_ARGUMENTS
        ) from None
    # Keep nulls: actions treat them as unset, and lookups can match null.
    return {
        **validated.model_dump(mode="json"),
        **operation.fixed_args,
        spec.pinned_arg: spec.pinned_value(grant.resource_id, resource),
    }


async def execute_resource_tool(
    tool_name: str,
    args: dict[str, Any],
    claims: MCPTokenClaims,
    *,
    tool_call_id: str | None = None,
) -> str:
    """Run one granted resource tool on its pinned resource and return JSON."""
    if tool_name in claims.deferred_actions:
        raise ToolError(f"Tool '{tool_name}' requires approval")
    # The signed grant is the only authority; the name is just its key.
    if (grant := claims.resource_grants.get(tool_name)) is None:
        logger.warning(
            "Resource tool not authorized",
            tool_name=tool_name,
            workspace_id=str(claims.workspace_id),
        )
        raise ToolError(f"Tool '{tool_name}' not authorized")
    ctx_role.set(build_role_from_claims(claims))
    try:
        action = granted_operation(grant).action
        action_args = await resource_tool_call_args(
            grant, args, workspace_id=claims.workspace_id
        )
    except ResourceToolError as e:
        logger.warning(
            "Resource tool call rejected",
            tool_name=tool_name,
            workspace_id=str(claims.workspace_id),
            code=e.code,
        )
        raise ToolError(str(e)) from None
    registry_lock = claims.registry_lock
    if registry_lock is None or action not in registry_lock.actions:
        raise ToolError(f"Tool '{tool_name}' not bound in registry lock")
    with action_tool_errors(action, claims):
        result = await execute_granted_action(
            action, action_args, claims, registry_lock, tool_call_id=tool_call_id
        )
        return json.dumps(result, default=str)
