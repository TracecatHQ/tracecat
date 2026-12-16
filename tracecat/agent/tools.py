"""Functions that create and call tools added to the agent.

This module provides harness-agnostic tool building from the Tracecat registry.
Tools use canonical action names (with dots, e.g., 'core.cases.list_cases').
Harness-specific adapters are responsible for converting to their required format.
"""

from __future__ import annotations

from dataclasses import dataclass

from tracecat_registry._internal.models import RegistrySecretType

from tracecat.agent.common.exceptions import (
    AgentToolLimitExceededError,
    AgentToolResolutionError,
)
from tracecat.agent.types import Tool
from tracecat.config import TRACECAT__AGENT_MAX_TOOLS
from tracecat.dsl.enums import PlatformAction
from tracecat.logger import logger
from tracecat.registry.actions.service import (
    IndexedActionResult,
    RegistryActionsService,
)
from tracecat.registry.actions.types import MissingActionAttribution

# This controls which registry actions are exposed to agents. Execution-policy
# enforcement is handled separately.
EXCLUDED_AGENT_ACTIONS: frozenset[str] = frozenset({PlatformAction.RUN_PYTHON})


async def create_tool_from_registry(
    action_name: str,
    indexed_result: IndexedActionResult,
    *,
    tool_approvals: dict[str, bool] | None = None,
) -> Tool:
    """Create a Tool from a registry action using index-based lookup.

    Args:
        action_name: Full canonical action name (e.g., "core.http_request")
        indexed_result: Pre-fetched IndexedActionResult containing index entry and manifest
        tool_approvals: Tool approval requirements by tool name

    Returns:
        A Tool with canonical action name and JSON schema

    Raises:
        ValueError: If action has no description or is not found in manifest
    """
    # Get requires_approval from index_entry options
    options = indexed_result.index_entry.options or {}
    requires_approval = options.get("requires_approval", False)

    if tool_approvals and action_name in tool_approvals:
        requires_approval = tool_approvals[action_name]

    # Read description and JSON schema directly from the manifest action.
    # This avoids importing the action module (which may not be installed
    # in this process for custom/git-synced UDF actions). The manifest
    # already stores the pre-computed interface from registry sync time.
    manifest_action = indexed_result.manifest.actions.get(action_name)
    if not manifest_action:
        raise ValueError(f"Action '{action_name}' not found in manifest")

    description = manifest_action.description
    if not description:
        raise ValueError(f"Action '{action_name}' has no description")

    parameters_json_schema = manifest_action.interface.get("expects", {})

    # Guard against malformed manifests where expects is a field map
    # (e.g. {"input": "str"}) rather than a proper JSON Schema object.
    # Valid schemas from model_json_schema() always have "properties" or "type".
    if (
        parameters_json_schema
        and "properties" not in parameters_json_schema
        and "type" not in parameters_json_schema
    ):
        raise ValueError(
            f"Action '{action_name}' has a malformed interface schema: "
            f"expected a JSON Schema object with 'type'/'properties', "
            f"got {set(parameters_json_schema.keys())}"
        )

    return Tool(
        name=action_name,  # Canonical name with dots
        description=description,
        parameters_json_schema=parameters_json_schema,
        requires_approval=requires_approval,
    )


@dataclass
class CreateToolResult:
    """Result of creating a single tool from a registry action."""

    tool: Tool
    """The created tool."""
    collected_secrets: set[RegistrySecretType]
    """Secrets collected during tool creation."""
    action_name: str
    """The canonical action name (with dots)."""


async def create_single_tool(
    indexed_result: IndexedActionResult,
    action_name: str,
    tool_approvals: dict[str, bool] | None = None,
) -> CreateToolResult | None:
    """Create a single tool from an indexed action result.

    Args:
        indexed_result: The indexed action result containing index entry and manifest
        action_name: The canonical action name (namespace.name)
        tool_approvals: Tool approval requirements by tool name

    Returns:
        CreateToolResult containing the tool and metadata, or None if creation failed
    """
    collected_secrets: set[RegistrySecretType] = set()

    try:
        # Use manifest-based secret aggregation instead of DB queries
        action_secrets = RegistryActionsService.aggregate_secrets_from_manifest(
            indexed_result.manifest,
            action_name,
        )
        collected_secrets.update(action_secrets)

        tool = await create_tool_from_registry(
            action_name,
            indexed_result,
            tool_approvals=tool_approvals,
        )

        return CreateToolResult(
            tool=tool,
            collected_secrets=collected_secrets,
            action_name=action_name,
        )
    except Exception as e:
        logger.error(
            "Failed to create tool from registry action",
            action_name=action_name,
            error=str(e),
        )
        return None


@dataclass
class BuildToolsResult:
    """Result of building tools from registry actions."""

    tools: list[Tool]
    """List of tools with canonical action names."""
    collected_secrets: set[RegistrySecretType]
    """All secrets required by the tools."""


async def build_agent_tools(
    namespaces: list[str] | None = None,
    actions: list[str] | None = None,
    tool_approvals: dict[str, bool] | None = None,
    max_tools: int = TRACECAT__AGENT_MAX_TOOLS,
) -> BuildToolsResult:
    """Build tools from a list of actions using index-based lookups.

    Args:
        namespaces: Optional list of namespace prefixes to filter by
        actions: List of canonical action names to build tools for. Excluded agent
            actions are ignored.
        tool_approvals: Tool approval requirements by tool name
        max_tools: Maximum number of tools allowed

    Returns:
        BuildToolsResult containing tools and collected secrets

    Raises:
        AgentToolResolutionError: If actions are missing or fail to build.
        AgentToolLimitExceededError: If max_tools is exceeded.
    """
    included_actions = [
        action_name
        for action_name in actions or []
        if action_name not in EXCLUDED_AGENT_ACTIONS
    ]
    if not included_actions:
        return BuildToolsResult(tools=[], collected_secrets=set())

    tools: list[Tool] = []
    collected_secrets: set[RegistrySecretType] = set()

    async with RegistryActionsService.with_session() as service:
        # Use index-based lookup instead of querying action tables
        indexed_results = await service.get_actions_from_index(included_actions)

        failed_actions: set[str] = set()
        failed_custom_actions: set[str] = set()

        # Check for missing actions
        found_actions = set(indexed_results.keys())
        missing_actions = set(included_actions) - found_actions

        for action_name, indexed_result in indexed_results.items():
            logger.debug(f"Building tool for action: {action_name}")

            # Apply namespace filtering if specified
            if namespaces:
                if not any(action_name.startswith(ns) for ns in namespaces):
                    continue

            result = await create_single_tool(
                indexed_result,
                action_name,
                tool_approvals=tool_approvals,
            )

            if result is None:
                if indexed_result.source == "org":
                    failed_custom_actions.add(action_name)
                else:
                    failed_actions.add(action_name)
                continue

            collected_secrets.update(result.collected_secrets)
            tools.append(result.tool)

        attribution = (
            await service.classify_missing_actions(sorted(missing_actions))
            if missing_actions
            else MissingActionAttribution()
        )
    missing_platform_actions = attribution.platform
    entitlement_denied_actions = attribution.entitlement_denied

    if missing_actions or failed_actions or failed_custom_actions:
        logger.warning(
            "Unable to build the requested agent tools",
            missing_actions=sorted(missing_actions),
            missing_platform_actions=sorted(missing_platform_actions),
            entitlement_denied_actions=sorted(entitlement_denied_actions),
            failed_actions=sorted(failed_actions),
            failed_custom_actions=sorted(failed_custom_actions),
        )
        raise AgentToolResolutionError(
            missing_actions=frozenset(
                missing_actions - missing_platform_actions - entitlement_denied_actions
            ),
            missing_platform_actions=missing_platform_actions,
            entitlement_denied_actions=entitlement_denied_actions,
            failed_actions=frozenset(failed_actions),
            failed_custom_actions=frozenset(failed_custom_actions),
        )

    if max_tools > 0 and len(tools) > max_tools:
        raise AgentToolLimitExceededError(requested=len(tools), limit=max_tools)

    return BuildToolsResult(tools=tools, collected_secrets=collected_secrets)


def denormalize_tool_name(tool_name: str) -> str:
    """Convert MCP tool name format to canonical action name.

    MCP tool names use double underscores, canonical names use dots.

    Args:
        tool_name: MCP format name (e.g., "core__cases__list_cases")

    Returns:
        Canonical action name (e.g., "core.cases.list_cases")
    """
    return tool_name.replace("__", ".")
