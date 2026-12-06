"""Resolve authored and skill-derived tools before evaluating preset policy."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Iterable, Mapping, Sequence

from tracecat.agent.mcp.utils import (
    MCP_TOOL_NAME_RE,
    REGISTRY_MCP_SERVER_NAME,
    normalize_mcp_tool_name,
)
from tracecat.agent.preset.types import (
    EffectivePresetTools,
    PresetToolInputs,
    PresetToolSource,
)
from tracecat.agent.skill.dependencies import SkillToolDependencyService
from tracecat.agent.skill.library.catalog import load_library
from tracecat.agent.skill.types import SkillMcpGrant, SkillToolMetadata
from tracecat.agent.tools import EXCLUDED_AGENT_ACTIONS
from tracecat.builtin_bundle.gate import inactive_builtin_skill_connections
from tracecat.db.models import MCPIntegration, SkillVersion
from tracecat.integrations.schemas import MCPToolSummary
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.service import BaseWorkspaceService


class PresetToolPolicyService(BaseWorkspaceService):
    """Batch metadata loading shared by runtime, authoring, and API reporting.

    This resolves policy, not credentials or remote tool discovery. Runtime
    dependency validation and execution-time policy guards remain authoritative.
    """

    service_name = "preset_tool_policy"

    async def resolve_many(
        self, inputs: Sequence[PresetToolInputs]
    ) -> dict[uuid.UUID, EffectivePresetTools]:
        if not inputs:
            return {}
        metadata = await SkillToolDependencyService(
            self.session, role=self.role
        ).load_metadata(
            list({vid for item in inputs for vid in item.skill_version_ids}),
            mcp_integration_ids=[
                mid for item in inputs for mid in item.mcp_integrations
            ],
        )
        skill_names = {
            *(slug for item in inputs for slug in item.library_skills),
            *(version.name for version in metadata.versions.values()),
        }
        inactive_vendors = await inactive_builtin_skill_connections(
            self.session, self.role, skill_names=skill_names
        )
        policies = {
            item.key: resolve_tool_policy(
                item,
                metadata.versions,
                metadata.integrations,
                inactive_skill_vendors=inactive_vendors,
            )
            for item in inputs
        }
        defaults = await self.registry_approval_defaults(
            action for policy in policies.values() for action in policy.actions
        )
        return {
            key: apply_registry_approval_defaults(policy, defaults)
            for key, policy in policies.items()
        }

    async def resolve(
        self, inputs: PresetToolInputs, metadata: SkillToolMetadata
    ) -> EffectivePresetTools:
        """Resolve one preset's policy from already loaded metadata."""
        skill_names = {
            *inputs.library_skills,
            *(
                metadata.versions[vid].name
                for vid in inputs.skill_version_ids
                if vid in metadata.versions
            ),
        }
        inactive_vendors = await inactive_builtin_skill_connections(
            self.session, self.role, skill_names=skill_names
        )
        policy = resolve_tool_policy(
            inputs,
            metadata.versions,
            metadata.integrations,
            inactive_skill_vendors=inactive_vendors,
        )
        defaults = await self.registry_approval_defaults(policy.actions)
        return apply_registry_approval_defaults(policy, defaults)

    async def registry_approval_defaults(self, actions: Iterable[str]) -> set[str]:
        """Return the actions whose registry entry requires approval by default.

        Runtime compilation applies the same defaults, so eligibility and
        attachment checks must see them too.
        """
        names = set(actions)
        if not names:
            # An empty key filter would list every action.
            return set()
        # Selects the same index rows as compilation's get_actions_from_index
        # without loading manifests, which approval options do not need.
        entries = await RegistryActionsService(
            self.session, role=self.role
        ).list_actions_from_index(include_keys=names, include_marked=True)
        return {
            f"{entry.namespace}.{entry.name}"
            for entry, _origin in entries
            if entry.options.get("requires_approval") is True
        }


def apply_registry_approval_defaults(
    policy: EffectivePresetTools, defaults: set[str]
) -> EffectivePresetTools:
    """Require approval for registry defaults unless a rule says otherwise."""
    approvals = dict(policy.tool_approvals)
    for action in policy.actions:
        if action in defaults:
            approvals.setdefault(action, True)
    return dataclasses.replace(policy, tool_approvals=approvals)


def resolve_tool_policy(
    inputs: PresetToolInputs,
    versions: Mapping[uuid.UUID, SkillVersion],
    integrations: Mapping[uuid.UUID, MCPIntegration],
    *,
    inactive_skill_vendors: Mapping[str, str] | None = None,
) -> EffectivePresetTools:
    """Combine declarations, then derive policy once regardless of origin."""
    registry_sources = [PresetToolSource(tool_id=tool) for tool in inputs.actions]
    mcp_sources: list[tuple[SkillMcpGrant, PresetToolSource]] = []
    for raw_id in inputs.mcp_integrations:
        try:
            integration_id = uuid.UUID(raw_id)
        except ValueError:
            continue  # Runtime reference validation retains responsibility for bad IDs.
        mcp_sources.append(
            (
                SkillMcpGrant(integration_id, None),
                PresetToolSource(tool_id=f"mcp.{integration_id}"),
            )
        )
    for version_id in inputs.skill_version_ids:
        version = versions.get(version_id)
        if version is None:
            continue  # Read reporting must remain available for broken dependencies.
        registry_sources.extend(
            PresetToolSource(tool.tool_id, version.skill_id, version.name)
            for tool in version.tools
        )
        for tool in version.mcp_tools:
            if tool.mcp_integration_id is not None:
                mcp_sources.append(
                    (
                        SkillMcpGrant(
                            tool.mcp_integration_id,
                            frozenset([tool.tool_name]) if tool.tool_name else None,
                        ),
                        PresetToolSource(tool.tool_id, version.skill_id, version.name),
                    )
                )

    library = load_library()
    for slug in inputs.library_skills:
        if (entry := library.get(slug)) is None:
            continue  # Runtime staging fails loudly on unknown slugs.
        registry_sources.extend(
            PresetToolSource(tool_id, None, slug) for tool_id in entry.declared_tools
        )

    actions: dict[str, None] = {}
    skill_actions: dict[str, None] = {}
    active_sources: set[str] = set()
    inactive_sources: dict[str, str] = {}
    inactive_vendors = inactive_skill_vendors or {}
    blocked: list[PresetToolSource] = []
    for source in registry_sources:
        if inputs.namespaces and not any(
            source.tool_id.startswith(namespace) for namespace in inputs.namespaces
        ):
            blocked.append(source)
        elif source.tool_id not in EXCLUDED_AGENT_ACTIONS:
            actions[source.tool_id] = None
            is_skill = source.skill_id is not None or source.skill_name is not None
            if is_skill:
                skill_actions[source.tool_id] = None
            vendor = (
                inactive_vendors.get(source.skill_name)
                if source.skill_name is not None
                else None
            )
            if vendor is not None:
                inactive_sources.setdefault(source.tool_id, vendor)
            else:
                active_sources.add(source.tool_id)
    inactive_skill_actions = {
        tool_id: vendor
        for tool_id, vendor in inactive_sources.items()
        if tool_id in skill_actions and tool_id not in active_sources
    }

    grants: dict[uuid.UUID, set[str] | None] = {}
    internet_sources: list[PresetToolSource] = []
    for grant, source in mcp_sources:
        integration = integrations.get(grant.mcp_integration_id)
        if integration is not None and integration.server_type == "stdio":
            internet_sources.append(source)
        if grant.tool_names is None:
            grants[grant.mcp_integration_id] = None
        else:
            names = grants.setdefault(grant.mcp_integration_id, set())
            if names is not None:
                names.update(grant.tool_names)

    approvals = dict(inputs.tool_approvals)
    for integration_id, allowed_names in grants.items():
        integration = integrations.get(integration_id)
        # Stdio policy is enforced by the local transport, not HTTP discovery.
        if integration is None or integration.server_type == "stdio":
            continue
        for tool in (
            MCPToolSummary.validate_stored(
                integration.tools, mcp_integration_id=integration.id
            )
            or ()
        ):
            if (
                tool.enabled
                and tool.status == "available"
                and tool.requires_approval
                and MCP_TOOL_NAME_RE.fullmatch(tool.name)
                and (allowed_names is None or tool.name in allowed_names)
            ):
                key = normalize_mcp_tool_name(
                    f"mcp__{REGISTRY_MCP_SERVER_NAME}__mcp__{integration.slug}__{tool.name}"
                )
                approvals[key] = True

    return EffectivePresetTools(
        actions=tuple(actions),
        skill_actions=tuple(skill_actions),
        mcp_grants=tuple(
            SkillMcpGrant(
                integration_id, frozenset(names) if names is not None else None
            )
            for integration_id, names in grants.items()
        ),
        tool_approvals=approvals,
        mcp_slugs=tuple(
            sorted(
                integrations[integration_id].slug
                for integration_id in grants
                if integration_id in integrations
            )
        ),
        requires_internet_access=bool(internet_sources),
        blocked_tools=tuple(blocked),
        internet_sources=tuple(internet_sources),
        inactive_skill_actions=inactive_skill_actions,
    )
