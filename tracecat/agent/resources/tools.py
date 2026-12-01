"""Build, describe and run the tools generated for bound resources."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from tracecat.agent.common.types import MCPToolDefinition
from tracecat.agent.mcp.authorized_action import run_authorized_action
from tracecat.agent.mcp.executor import build_role_from_claims
from tracecat.agent.mcp.utils import (
    action_name_to_mcp_tool_name,
    sanitize_tool_description,
)
from tracecat.agent.resources.enums import ResourceKind, ResourceToolErrorCode
from tracecat.agent.resources.exceptions import ResourceToolError
from tracecat.agent.resources.kinds import (
    RESOURCE_KINDS,
    LoadedResources,
    granted_operation,
    load_resources,
)
from tracecat.agent.resources.names import resource_tool_names
from tracecat.agent.resources.types import ResourceBinding, ResourceToolGrant
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.authz.controls import has_scope
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session_context_manager
from tracecat.identifiers import WorkspaceID
from tracecat.logger import logger

_TEMPLATE_OPENER = "${{"
_LITERAL_ARGUMENTS_NOTE = (
    f"Arguments are literal values; '{_TEMPLATE_OPENER}' expressions are rejected."
)


async def _load(
    workspace_id: WorkspaceID, keys: Sequence[tuple[ResourceKind, uuid.UUID]]
) -> LoadedResources:
    async with get_async_session_context_manager() as session:
        return await load_resources(session, workspace_id, keys)


def _describe(
    grants: Mapping[str, ResourceToolGrant], loaded: LoadedResources
) -> dict[str, MCPToolDefinition]:
    # A resource deleted since the grant was minted drops its tools.
    definitions: dict[str, MCPToolDefinition] = {}
    for name, grant in grants.items():
        resource = loaded.get((grant.kind, grant.resource_id))
        if resource is None:
            continue
        operation = granted_operation(grant)
        try:
            arguments = resource.arguments(operation)
        except ResourceToolError as e:
            logger.warning(
                "Skipping resource tool whose arguments cannot be described",
                tool_name=name,
                code=e.code,
            )
            continue
        # Before the resource text, which may be truncated.
        note = f" {_LITERAL_ARGUMENTS_NOTE}" if arguments.model_fields else ""
        description = f"{operation.summary}.{note} {resource.description}"
        definitions[name] = MCPToolDefinition(
            name=name,
            description=sanitize_tool_description(description),
            parameters_json_schema=arguments.model_json_schema(),
        )
    return definitions


@dataclass(frozen=True, slots=True)
class ResourceToolBuild:
    grants: dict[str, ResourceToolGrant]
    definitions: dict[str, MCPToolDefinition]
    """Derived from ``grants``, exactly as the trusted server lists them."""


async def build_resource_tools(
    bindings: Sequence[ResourceBinding],
    *,
    workspace_id: WorkspaceID,
    scopes: frozenset[str],
) -> ResourceToolBuild:
    """Mint grants for an agent's bound resources and describe their tools.

    Only operations whose action ``scopes`` may execute are granted, as with
    a preset's own actions. Tools that cannot be described are not granted.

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
            if not has_scope(scopes, f"action:{operation.action}:execute"):
                logger.warning(
                    "Dropping resource tool the invoker cannot execute",
                    tool_name=name,
                    action=operation.action,
                )
                continue
            grants[name] = ResourceToolGrant(
                kind=binding.kind,
                resource_id=binding.resource_id,
                operation=operation.name,
            )
    definitions = _describe(grants, loaded)
    return ResourceToolBuild(
        grants={name: grant for name, grant in grants.items() if name in definitions},
        definitions=definitions,
    )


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


def _has_template_opener(value: Any) -> bool:
    match value:
        case str():
            return _TEMPLATE_OPENER in value
        case Mapping():
            return any(
                _has_template_opener(k) or _has_template_opener(v)
                for k, v in value.items()
            )
        case list():
            return any(_has_template_opener(item) for item in value)
        case _:
            return False


async def resource_tool_call_args(
    grant: ResourceToolGrant,
    args: Mapping[str, Any],
    *,
    workspace_id: WorkspaceID,
) -> dict[str, Any]:
    """Validate model arguments and add the grant's pinned resource argument.

    Raises:
        ResourceToolError: If the operation is unknown, the model supplies the
            pinned argument, unknown arguments or a template expression, or
            the resource is gone.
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
        validated = resource.arguments(operation).model_validate(dict(args))
    except ValidationError as e:
        raise ResourceToolError(
            f"Invalid arguments: {e}", code=ResourceToolErrorCode.INVALID_ARGUMENTS
        ) from None
    model_args = validated.model_dump(mode="json")
    if _has_template_opener(model_args):
        # The executor evaluates action args, so a template could read secrets.
        raise ResourceToolError(
            f"Arguments cannot contain '{_TEMPLATE_OPENER}' expressions",
            code=ResourceToolErrorCode.TEMPLATE_EXPRESSION,
        )
    # Keep nulls: actions treat them as unset, and lookups can match null.
    return {
        **model_args,
        **operation.fixed_args,
        spec.pinned_arg: resource.pinned_value,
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
    # Loading the resource reads workspace rows, so the role must be set first.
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
    if claims.registry_lock is None:
        # Grants are minted with a lock; a token without one is malformed.
        raise ToolError(f"Tool '{tool_name}' not bound in registry lock")
    return await run_authorized_action(
        action,
        action_args,
        claims,
        claims.registry_lock,
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        # Resource tools run internal core actions, never customer tunnels.
        tunnel=None,
    )
