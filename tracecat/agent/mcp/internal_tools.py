"""Internal tools for agent execution.

Internal tools are system-level tools that:
- Have direct database access (run on the trusted side)
- Are NOT part of the registry (not usable in workflows)
- Are authorized via JWT claims (allowed_internal_tools)
- Receive context from JWT claims (preset_id, workspace_id, etc.)

This module provides the builder assistant tools that help users
configure agent presets through natural language.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal, TypedDict, cast

from pydantic import BaseModel, ConfigDict, Field
from tracecat_registry import RegistryOAuthSecret, RegistrySecret

from tracecat import config
from tracecat.agent.common.types import MCPToolDefinition
from tracecat.agent.peers.constants import PEER_MESSAGE_MAX_LENGTH
from tracecat.agent.peers.types import (
    PeerAccessError,
    PeerBudgetExceededError,
    PeerBusyError,
    PeerDelivery,
)
from tracecat.agent.preset.schemas import AgentPresetUpdate
from tracecat.agent.session.schemas import (
    AgentSessionRead,
    AgentSessionReadWithMessages,
)
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.session.views import build_session_read
from tracecat.agent.tokens import InternalToolContext, MCPTokenClaims
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.contexts import ctx_role
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatValidationError,
)
from tracecat.integrations.enums import OAuthGrantType
from tracecat.integrations.schemas import ProviderKey
from tracecat.integrations.service import IntegrationService
from tracecat.logger import logger
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT

INTERNAL_TOOL_PREFIX = "internal."

# Tool name constants - these are the canonical names for internal tools
BUILDER_INTERNAL_TOOL_NAMES = [
    "internal.builder.get_preset_summary",
    "internal.builder.list_available_tools",
    "internal.builder.update_preset",
    "internal.builder.list_sessions",
    "internal.builder.get_session",
]

# Peer messaging tools, granted to a root session while it is in a peer group.
PEER_LIST_PEERS_TOOL = "internal.peers.list_peers"
PEER_SEND_MESSAGE_TOOL = "internal.peers.send_message"
PEER_INTERNAL_TOOL_NAMES = [PEER_LIST_PEERS_TOOL, PEER_SEND_MESSAGE_TOOL]

# Registry actions that are bundled with the builder assistant
# These are standard registry tools, not internal tools
BUILDER_BUNDLED_ACTIONS = [
    "core.cases.search_cases",
    "core.table.download",
    "core.table.get_table_metadata",
    "core.table.list_tables",
    "core.table.search_rows",
]


# Type for internal tool handlers
InternalToolHandler = Callable[
    [dict[str, Any], MCPTokenClaims], Awaitable[dict[str, Any]]
]


class AgentToolSummary(TypedDict):
    """Summary of an agent tool."""

    action_id: str
    description: str
    configured: bool
    missing_requirements: list[str]
    already_in_preset: bool


class InternalToolError(Exception):
    """Raised when an internal tool execution fails."""


class SecretRequirement(TypedDict):
    """Configuration requirement for a regular secret."""

    type: Literal["secret"]
    name: str
    required_keys: list[str]
    optional: bool


class OAuthRequirement(TypedDict):
    """Configuration requirement for a workspace OAuth integration."""

    type: Literal["oauth"]
    provider_id: str
    grant_type: str
    optional: bool


Requirement = SecretRequirement | OAuthRequirement


def _secrets_to_requirements(secrets: list[Any]) -> list[Requirement]:
    """Convert registry secret objects to simple requirement metadata."""
    requirements: list[Requirement] = []
    for secret in secrets:
        if isinstance(secret, RegistrySecret):
            requirements.append(
                {
                    "type": "secret",
                    "name": secret.name,
                    "required_keys": list(secret.keys or []),
                    "optional": secret.optional,
                }
            )
        elif isinstance(secret, RegistryOAuthSecret):
            requirements.append(
                {
                    "type": "oauth",
                    "provider_id": secret.provider_id,
                    "grant_type": secret.grant_type,
                    "optional": secret.optional,
                }
            )
    return requirements


def _evaluate_configuration(
    requirements: Sequence[Requirement | dict[str, Any]],
    workspace_inventory: dict[str, set[str]],
    org_inventory: dict[str, set[str]],
    oauth_inventory: set[ProviderKey],
) -> tuple[bool, list[str]]:
    """Evaluate whether required secret names/keys are configured."""
    missing: list[str] = []
    for requirement in requirements:
        if requirement.get("optional", False):
            continue
        requirement_type = requirement.get("type", "secret")
        if requirement_type == "oauth":
            oauth_requirement = cast(OAuthRequirement | dict[str, Any], requirement)
            provider_key = ProviderKey(
                id=cast(str, oauth_requirement["provider_id"]),
                grant_type=OAuthGrantType(cast(str, oauth_requirement["grant_type"])),
            )
            if provider_key not in oauth_inventory:
                missing.append(
                    "missing oauth integration: "
                    f"{provider_key.id} ({provider_key.grant_type.value})"
                )
            continue

        secret_requirement = cast(SecretRequirement | dict[str, Any], requirement)
        secret_name = cast(str, secret_requirement["name"])
        required_keys = set(cast(list[str], secret_requirement["required_keys"]))
        keys = workspace_inventory.get(secret_name)
        if keys is None:
            keys = org_inventory.get(secret_name)
        if keys is None:
            missing.append(f"missing secret: {secret_name}")
            continue
        for key in sorted(required_keys):
            if key not in keys:
                missing.append(f"missing key: {secret_name}.{key}")
    return len(missing) == 0, missing


async def _load_secret_inventory(
    role: Role,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Load workspace/org secret key inventories from default environment."""
    from tracecat.secrets.service import SecretsService, secret_key_names

    async with SecretsService.with_session(role=role) as svc:
        workspace_inventory: dict[str, set[str]] = {}
        org_inventory: dict[str, set[str]] = {}

        workspace_secrets = await svc.list_secrets()
        for secret in workspace_secrets:
            if secret.environment != DEFAULT_SECRETS_ENVIRONMENT:
                continue
            workspace_inventory[secret.name] = set(secret_key_names(svc, secret))

        org_secrets = await svc.list_org_secrets()
        for secret in org_secrets:
            if secret.environment != DEFAULT_SECRETS_ENVIRONMENT:
                continue
            org_inventory[secret.name] = set(secret_key_names(svc, secret))

    return workspace_inventory, org_inventory


async def _load_oauth_inventory(role: Role) -> set[ProviderKey]:
    """Load configured workspace OAuth integrations."""
    async with IntegrationService.with_session(role=role) as svc:
        integrations = await svc.list_integrations()
    return {
        ProviderKey(id=integration.provider_id, grant_type=integration.grant_type)
        for integration in integrations
    }


def _get_preset_id(context: InternalToolContext | None) -> uuid.UUID:
    """Extract preset_id from internal tool context."""
    if context is None or context.preset_id is None:
        raise InternalToolError("preset_id is required in internal_tool_context")
    return context.preset_id


def _build_role(claims: MCPTokenClaims) -> Role:
    """Build a Role from MCP token claims."""
    return Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=claims.workspace_id,
        organization_id=claims.organization_id,
        user_id=claims.user_id,
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-mcp"],
    )


async def _get_action_configuration(
    svc: RegistryActionsService,
    action_name: str,
    workspace_inventory: dict[str, set[str]],
    org_inventory: dict[str, set[str]],
    oauth_inventory: set[ProviderKey],
) -> tuple[bool, list[str]]:
    """Return (configured, missing_requirements) for an action."""
    indexed = await svc.get_action_from_index(action_name)
    if indexed is None:
        return False, [f"action not found: {action_name}"]

    secrets = svc.aggregate_secrets_from_manifest(indexed.manifest, action_name)
    requirements = _secrets_to_requirements(secrets)
    return _evaluate_configuration(
        requirements,
        workspace_inventory,
        org_inventory,
        oauth_inventory,
    )


# -----------------------------------------------------------------------------
# Internal Tool Handlers
# -----------------------------------------------------------------------------


async def get_preset_summary(
    args: dict[str, Any], claims: MCPTokenClaims
) -> dict[str, Any]:
    """Return the latest configuration for this agent preset, including tools and approval rules."""
    from tracecat.agent.preset.service import AgentPresetService

    preset_id = _get_preset_id(claims.internal_tool_context)
    role = _build_role(claims)
    ctx_role.set(role)

    async with AgentPresetService.with_session(role=role) as service:
        preset = await service.get_preset(preset_id)
        if not preset:
            raise InternalToolError(f"Agent preset with ID '{preset_id}' not found")
        preset_read = await service.build_preset_read(preset)

    return preset_read.model_dump(mode="json")


async def list_available_tools(
    args: dict[str, Any], claims: MCPTokenClaims
) -> dict[str, Any]:
    """Return the list of available actions in the registry index."""
    from tracecat.agent.preset.service import AgentPresetService

    query = args.get("query", "")
    if not query or len(query) < 1:
        raise InternalToolError("query parameter is required (1-100 characters)")
    if len(query) > 100:
        raise InternalToolError("query parameter must be at most 100 characters")

    preset_id = _get_preset_id(claims.internal_tool_context)
    role = _build_role(claims)
    ctx_role.set(role)
    workspace_inventory, org_inventory = await _load_secret_inventory(role)
    oauth_inventory = await _load_oauth_inventory(role)
    preset_action_set: set[str] = set()

    async with AgentPresetService.with_session(role=role) as preset_service:
        preset = await preset_service.get_preset(preset_id)
        if preset:
            preset_action_set = set(preset.actions or [])

    # Search using registry index instead of RegistryAction table
    async with RegistryActionsService.with_session(role=role) as svc:
        entries = await svc.search_actions_from_index(query)
        logger.info(
            "Listed available actions from index",
            query_term=query,
            count=len(entries),
        )
        tools: list[AgentToolSummary] = []
        for entry, _ in entries:
            action_name = f"{entry.namespace}.{entry.name}"
            configured, missing_requirements = await _get_action_configuration(
                svc,
                action_name,
                workspace_inventory,
                org_inventory,
                oauth_inventory,
            )
            tools.append(
                AgentToolSummary(
                    action_id=action_name,
                    description=entry.description,
                    configured=configured,
                    missing_requirements=missing_requirements,
                    already_in_preset=action_name in preset_action_set,
                )
            )
        return {"tools": tools}


async def update_preset(args: dict[str, Any], claims: MCPTokenClaims) -> dict[str, Any]:
    """Patch selected fields on the agent preset and return the updated record.

    Only include fields you want to change - omit unchanged fields so they remain untouched.
    Supported fields include:
    - `instructions`: system prompt text.
    - `actions`: list of allowed tool/action identifiers.
    - `namespaces`: optional namespaces to scope dynamic tool discovery.
    - `tool_approvals`: map of `{tool_name: bool}` where `true` means auto-run with no approval and `false` requires manual approval.
    """
    from tracecat.agent.preset.service import AgentPresetService

    preset_id = _get_preset_id(claims.internal_tool_context)
    role = _build_role(claims)
    ctx_role.set(role)

    # Validate and parse the update params
    try:
        params = AgentPresetUpdate.model_validate(args)
    except Exception as e:
        raise InternalToolError(f"Invalid update parameters: {e}") from e

    if not params.model_fields_set and not params.keeps_thinking_on:
        raise InternalToolError("Provide at least one field to update.")

    async with AgentPresetService.with_session(role=role) as service:
        preset = await service.get_preset(preset_id)
        if not preset:
            raise InternalToolError(f"Agent preset with ID '{preset_id}' not found")

        if params.actions is not None:
            current_actions = set(preset.actions or [])
            proposed_actions = set(params.actions)
            added_actions = sorted(proposed_actions - current_actions)
            if added_actions:
                workspace_inventory, org_inventory = await _load_secret_inventory(role)
                oauth_inventory = await _load_oauth_inventory(role)
                async with RegistryActionsService.with_session(
                    role=role
                ) as registry_svc:
                    unconfigured: list[dict[str, Any]] = []
                    for action_name in added_actions:
                        configured, missing = await _get_action_configuration(
                            registry_svc,
                            action_name,
                            workspace_inventory,
                            org_inventory,
                            oauth_inventory,
                        )
                        if not configured:
                            unconfigured.append(
                                {"action": action_name, "missing_requirements": missing}
                            )
                if unconfigured:
                    raise InternalToolError(
                        "Cannot add unconfigured tools. Missing requirements: "
                        + ", ".join(
                            f"{item['action']} ({'; '.join(item['missing_requirements'])})"
                            for item in unconfigured
                        )
                    )
        try:
            updated = await service.update_preset(preset, params)
        except TracecatValidationError as error:
            # Surface builder validation issues as errors that the agent can retry
            raise InternalToolError(str(error)) from error
        updated_read = await service.build_preset_read(updated)

    return updated_read.model_dump(mode="json")


async def list_sessions(args: dict[str, Any], claims: MCPTokenClaims) -> dict[str, Any]:
    """List workspace sessions where this agent preset is used."""
    from tracecat.agent.session.service import AgentSessionService

    preset_id = _get_preset_id(claims.internal_tool_context)
    role = _build_role(claims)
    ctx_role.set(role)

    limit = args.get("limit", 50)
    if not isinstance(limit, int) or limit < 1 or limit > 100:
        limit = 50

    created_by: uuid.UUID | None = None
    if created_by_value := args.get("created_by"):
        if isinstance(created_by_value, uuid.UUID):
            created_by = created_by_value
        elif isinstance(created_by_value, str):
            try:
                created_by = uuid.UUID(created_by_value)
            except ValueError as e:
                raise InternalToolError(
                    f"Invalid created_by format: {created_by_value}"
                ) from e
        else:
            raise InternalToolError(f"Invalid created_by format: {created_by_value}")

    try:
        async with AgentSessionService.with_session(role=role) as service:
            sessions = await service.list_sessions(
                created_by=created_by,
                entity_type=AgentSessionEntity.AGENT_PRESET,
                entity_id=preset_id,
                limit=limit,
            )
            return {
                "sessions": [
                    AgentSessionRead.model_validate(
                        session, from_attributes=True
                    ).model_dump(mode="json")
                    for session in sessions
                ]
            }
    except InternalToolError:
        raise
    except Exception as e:
        logger.error("Failed to list sessions", error=str(e), preset_id=str(preset_id))
        raise InternalToolError("Unable to list sessions at this time.") from e


async def get_session(args: dict[str, Any], claims: MCPTokenClaims) -> dict[str, Any]:
    """Get the full message history and metadata for a specific agent session."""
    from tracecat.agent.session.service import AgentSessionService

    preset_id = _get_preset_id(claims.internal_tool_context)
    role = _build_role(claims)
    ctx_role.set(role)

    session_id_str = args.get("session_id")
    if not session_id_str:
        raise InternalToolError("session_id parameter is required")

    try:
        session_id = uuid.UUID(session_id_str)
    except ValueError as e:
        raise InternalToolError(f"Invalid session_id format: {session_id_str}") from e

    try:
        async with AgentSessionService.with_session(role=role) as service:
            session = await service.get_session(session_id)
            if (
                not session
                or AgentSessionEntity(session.entity_type)
                is not AgentSessionEntity.AGENT_PRESET
                or session.entity_id != preset_id
            ):
                raise InternalToolError(f"Session {session_id} not found.")

            messages = await service.list_messages(session.id)
            return AgentSessionReadWithMessages(
                **build_session_read(
                    session, role, access=await service.session_access(session)
                ).model_dump(),
                messages=messages,
            ).model_dump(mode="json")
    except InternalToolError:
        raise
    except Exception as e:
        logger.error("Failed to get session", error=str(e), session_id=session_id_str)
        raise InternalToolError(f"Unable to retrieve session {session_id_str}.") from e


def _peer_role(claims: MCPTokenClaims) -> Role:
    """The role peer tools look up sessions as: the workspace's gateway.

    Delivery itself acts as the person running the sending turn
    (``claims.user_id``), not as the sending session's owner.
    """
    return Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=claims.workspace_id,
        organization_id=claims.organization_id,
        user_id=None,
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-mcp"],
    )


class _SendPeerMessageParams(BaseModel):
    """Parameters for the peer send_message tool.

    The sender and hop count never come from here: the sender is the calling
    token's session, and the hop count is computed server-side.
    """

    model_config = ConfigDict(extra="forbid")

    session_id: uuid.UUID = Field(
        ..., description="The peer's session ID, from list_peers."
    )
    message: str = Field(
        ...,
        description="The message to send.",
        min_length=1,
        max_length=PEER_MESSAGE_MAX_LENGTH,
    )
    interrupt: bool = Field(
        default=False,
        description=(
            "Deliver into the peer's running turn now instead of queueing the"
            " message for its next turn. Only for urgent corrections."
        ),
    )


async def list_peers(args: dict[str, Any], claims: MCPTokenClaims) -> dict[str, Any]:
    """List the other sessions in this session's peer group."""
    from tracecat.agent.session.service import AgentSessionService

    role = _peer_role(claims)
    ctx_role.set(role)
    try:
        async with AgentSessionService.with_session(role=role) as service:
            peers = await service.list_peer_sessions(
                claims.session_id, sender_user_id=claims.user_id
            )
    except PeerAccessError as e:
        raise InternalToolError(str(e)) from e
    return {
        "peers": [
            {"session_id": str(peer.session_id), "title": peer.title} for peer in peers
        ]
    }


async def send_peer_message(
    args: dict[str, Any], claims: MCPTokenClaims
) -> dict[str, Any]:
    """Send a message to a peer session without waiting for a reply."""
    from tracecat.agent.session.service import (
        AgentSessionService,
        SessionAwaitingApprovalsError,
    )

    try:
        params = _SendPeerMessageParams.model_validate(args)
    except ValueError as e:
        raise InternalToolError(f"Invalid arguments: {e}") from e
    role = _peer_role(claims)
    ctx_role.set(role)
    try:
        async with AgentSessionService.with_session(role=role) as service:
            result = await service.deliver_peer_message(
                from_session_id=claims.session_id,
                to_session_id=params.session_id,
                text=params.message,
                interrupt=params.interrupt,
                sender_user_id=claims.user_id,
            )
    except SessionAwaitingApprovalsError as e:
        raise InternalToolError(
            "The peer is waiting for a person to decide approvals. Try again later."
        ) from e
    except (
        # Includes PeerAccessError, and a session the sender may not run turns in.
        TracecatAuthorizationError,
        PeerBudgetExceededError,
        PeerBusyError,
        TracecatValidationError,
    ) as e:
        raise InternalToolError(str(e)) from e
    note = (
        "The outcome was lost and the message may have arrived; do not send it again."
        if result.delivery is PeerDelivery.UNCERTAIN
        else "Replies arrive later as new messages; do not wait for one."
    )
    return {
        "status": result.delivery.value,
        "message_id": str(result.message_id),
        "hop_count": result.hop_count,
        "note": note,
    }


# -----------------------------------------------------------------------------
# Internal Tool Registry
# -----------------------------------------------------------------------------

INTERNAL_TOOL_HANDLERS: dict[str, InternalToolHandler] = {
    "internal.builder.get_preset_summary": get_preset_summary,
    "internal.builder.list_available_tools": list_available_tools,
    "internal.builder.update_preset": update_preset,
    "internal.builder.list_sessions": list_sessions,
    "internal.builder.get_session": get_session,
    PEER_LIST_PEERS_TOOL: list_peers,
    PEER_SEND_MESSAGE_TOOL: send_peer_message,
}


# -----------------------------------------------------------------------------
# Tool Definitions for MCP
# -----------------------------------------------------------------------------


class _ListAvailableToolsParams(BaseModel):
    """Parameters for list_available_tools."""

    query: str = Field(
        ...,
        description="The query to search for actions.",
        min_length=1,
        max_length=100,
    )


class _ListSessionsParams(BaseModel):
    """Parameters for list_sessions."""

    limit: int = Field(
        default=config.TRACECAT__LIMIT_AGENT_SESSIONS_DEFAULT,
        description="Maximum number of sessions to return.",
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    )
    created_by: uuid.UUID | None = Field(
        default=None,
        description="Filter by session creator. Omit to list the entire workspace.",
    )


class _GetSessionParams(BaseModel):
    """Parameters for get_session."""

    session_id: str = Field(
        ...,
        description="The UUID of the session to retrieve.",
    )


def get_builder_internal_tool_definitions() -> dict[str, MCPToolDefinition]:
    """Return MCPToolDefinition for each builder internal tool.

    These definitions are used by the proxy MCP server to expose the tools
    to the agent runtime with proper JSON schemas.
    """
    return {
        "internal.builder.get_preset_summary": MCPToolDefinition(
            name="internal.builder.get_preset_summary",
            description="Return the latest configuration for this agent preset, including tools and approval rules.",
            parameters_json_schema={
                "type": "object",
                "properties": {},
                "required": [],
            },
        ),
        "internal.builder.list_available_tools": MCPToolDefinition(
            name="internal.builder.list_available_tools",
            description="Return available actions with configuration readiness metadata. Use this to suggest useful tools and only add configured ones.",
            parameters_json_schema=_ListAvailableToolsParams.model_json_schema(),
        ),
        "internal.builder.update_preset": MCPToolDefinition(
            name="internal.builder.update_preset",
            description=(
                "Patch selected fields on the agent preset and return the updated record. "
                "Only include fields you want to change. "
                "Supported fields: instructions (system prompt), actions (list of tool identifiers), "
                "namespaces (scope for tool discovery), tool_approvals"
                " (map of tool_name to bool. If true, require human-in-the-loop approval. "
                "If false, auto-run tool without approval), resource_bindings"
                " (tables and cases as {kind: table|case, resource_id, access: read|write};"
                " replaces the whole list, so include the current bindings you keep). "
                "New actions can only be added when they are configured (required secrets/keys available)."
            ),
            parameters_json_schema=AgentPresetUpdate.model_json_schema(),
        ),
        "internal.builder.list_sessions": MCPToolDefinition(
            name="internal.builder.list_sessions",
            description=(
                "List workspace agent sessions where this preset is being used. "
                "Returns all teammates by default; optionally filter by creator."
            ),
            parameters_json_schema=_ListSessionsParams.model_json_schema(),
        ),
        "internal.builder.get_session": MCPToolDefinition(
            name="internal.builder.get_session",
            description="Get the full message history and metadata for a specific agent session.",
            parameters_json_schema=_GetSessionParams.model_json_schema(),
        ),
    }


def get_peer_internal_tool_definitions() -> dict[str, MCPToolDefinition]:
    """Return MCPToolDefinition for each peer messaging tool."""
    return {
        PEER_LIST_PEERS_TOOL: MCPToolDefinition(
            name=PEER_LIST_PEERS_TOOL,
            description=(
                "List the other agent sessions in your peer group, with their"
                " session IDs and titles. Only these peers can receive your"
                " peer messages."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {},
                "required": [],
            },
        ),
        PEER_SEND_MESSAGE_TOOL: MCPToolDefinition(
            name=PEER_SEND_MESSAGE_TOOL,
            description=(
                "Send a message to a peer agent session from list_peers. Returns"
                " at once: an idle peer starts working on it, a busy peer gets it"
                " after its current turn. Never wait for a reply; replies arrive"
                " later as new messages naming the sender. Message chains have a"
                " hop limit, so do not reply to a reply unless needed."
            ),
            parameters_json_schema=_SendPeerMessageParams.model_json_schema(),
        ),
    }
