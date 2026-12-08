"""Service layer for managing agent presets."""

from __future__ import annotations

import dataclasses
import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import sqlalchemy as sa
from slugify import slugify
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only, selectinload

from tracecat import config
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.backends.registry import subagent_approvals_available
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.model_lookup import (
    get_context_window_warning,
    query_selected_model_facts,
)
from tracecat.agent.catalog.service import AgentCatalogService
from tracecat.agent.catalog.types import ModelContextWindowWarning, ModelSelection
from tracecat.agent.channels.bots.platform_app import is_live_platform_install
from tracecat.agent.channels.legacy.service import AgentChannelService
from tracecat.agent.common.config import AGENT_RUNTIME_PROTECTED_ENV_VARS
from tracecat.agent.common.types import (
    ENABLE_THINKING_ON_LEVEL,
    MCPHttpServerConfig,
    MCPServerConfig,
    MCPServerToolSummary,
    MCPStdioServerConfig,
    is_stdio_mcp_server,
)
from tracecat.agent.default_model import resolve_org_default_model
from tracecat.agent.mcp.plugin_tools import agent_plugin_tools
from tracecat.agent.mcp.utils import is_tracecat_registry_server_name
from tracecat.agent.preset.resolver import resolve_agents_config
from tracecat.agent.preset.resources import PresetResourceBindingService
from tracecat.agent.preset.schemas import (
    INHERITED_MODEL_SENTINEL,
    AgentPresetChannelTool,
    AgentPresetChannelToolGroup,
    AgentPresetChannelToolsRead,
    AgentPresetCreate,
    AgentPresetRead,
    AgentPresetReadMinimal,
    AgentPresetSkillBindingBase,
    AgentPresetSkillBindingChange,
    AgentPresetSkillBindingRead,
    AgentPresetToolPolicyPreview,
    AgentPresetToolPolicyRead,
    AgentPresetUpdate,
    AgentPresetVersionDiff,
    AgentPresetVersionRead,
    AgentPresetVersionReadMinimal,
    PresetToolSourceRead,
    ScalarFieldChange,
    StringListFieldChange,
    ToolApprovalFieldChange,
    ToolTunnelFieldChange,
    _agent_preset_capabilities,
    build_agent_preset_read_minimal,
    build_agent_preset_tool_summary,
    build_subagent_eligibility,
    exposed_preset_model_field,
    is_inherited_model,
)
from tracecat.agent.preset.tool_policy import (
    PresetToolPolicyService,
)
from tracecat.agent.preset.types import (
    EffectivePresetTools,
    PresetToolInputs,
    SkillBindingSpec,
    StdioMCPIntegrationSnapshot,
)
from tracecat.agent.resources.kinds import resource_tool_count
from tracecat.agent.resources.types import ResourceBinding, merge_resource_bindings
from tracecat.agent.skill.bindings import (
    SkillBindingService,
    validate_no_duplicate_skill_ids,
)
from tracecat.agent.skill.dependencies import SkillToolDependencyService
from tracecat.agent.skill.types import SkillMcpGrant
from tracecat.agent.subagents import (
    AgentSubagentsConfig,
    ResolvedAgentsConfig,
    ResolvedAttachedSubagentRef,
    has_manual_tool_approvals,
)
from tracecat.agent.types import (
    AgentConfig,
    OutputType,
    granted_tool_tunnels,
)
from tracecat.audit.logger import audit_log
from tracecat.audit.service import AuditService
from tracecat.authz.controls import require_scope
from tracecat.content_pack.flag import content_pack_enabled
from tracecat.content_pack.gate import (
    gate_resolved_skills,
)
from tracecat.content_pack.types import BUILTIN_SLUG_PREFIX
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import (
    AgentCatalog,
    AgentChannelBot,
    AgentPreset,
    AgentPresetSkill,
    AgentPresetVersion,
    AgentPresetVersionSkill,
    AgentProviderKeyBinding,
    MCPIntegration,
    ResponseAction,
    Skill,
    SkillVersion,
    Workspace,
    WorkspaceTunnel,
)
from tracecat.db.soft_delete import with_deleted
from tracecat.dsl.common import create_default_execution_context
from tracecat.exceptions import (
    PresetDefaultModelUnavailableError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.executor.secret_preprocessors import collect_mask_values
from tracecat.executor.service import get_workspace_variables
from tracecat.expressions.eval import collect_expressions, eval_templated_object
from tracecat.integrations.enums import MCPAuthType
from tracecat.integrations.mcp_validation import (
    MCPConfigurationError,
    MCPSecretResolutionError,
    MCPValidationError,
    sanitize_mcp_command_args,
    validate_mcp_command_config,
)
from tracecat.integrations.schemas import MCPToolSummary
from tracecat.integrations.service import IntegrationService
from tracecat.logger import logger
from tracecat.managed_resources.guard import (
    bypass_active,
    ensure_unmanaged,
    hold_for_customer_write,
    is_managed,
)
from tracecat.managed_resources.presets import (
    ensure_preset_update_allowed,
    with_customer_skill_bindings,
)
from tracecat.managed_resources.values import changed_fields
from tracecat.pagination import (
    BaseCursorPaginator,
    CursorPaginatedResponse,
    CursorPaginationParams,
)
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.secrets import secrets_manager
from tracecat.secrets.common import call_with_masked_errors
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.service import BaseWorkspaceService
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.enums import SyncResourceType

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from tracecat.auth.types import Role


_MANAGED_DERIVED_FIELDS = ("enable_internet_access", "tool_tunnels")
"""Preset fields derived from its skills that a managed preset must keep."""


def ensure_model_inheritance_enabled() -> None:
    """Refuse to start default-model inheritance while the feature is off.

    Inheritance ships with the ``builtin-content-pack`` flag, so nothing writes
    an inheriting preset before every pod can run one. Presets that already
    inherit keep working; only new inheritance is refused.

    Raises:
        TracecatValidationError: When the builtin content pack is disabled.
    """
    if not content_pack_enabled():
        raise TracecatValidationError(
            "Inheriting the workspace default model requires the "
            "builtin-content-pack feature flag",
            detail={"code": "inherit_default_model_disabled"},
        )


def resolve_legacy_enable_thinking(
    params: AgentPresetUpdate, current: ReasoningLevel | None
) -> AgentPresetUpdate:
    """Apply a legacy ``enable_thinking: true``, which turns only an off preset on."""
    if not params.enable_thinking:
        return params
    values = {
        # Dynamic field lookup from model_fields_set preserves nested models.
        field: getattr(params, field)
        for field in params.model_fields_set - {"enable_thinking"}
    }
    if current == ReasoningLevel.OFF:
        values["reasoning_effort"] = ENABLE_THINKING_ON_LEVEL
    return AgentPresetUpdate.model_construct(_fields_set=set(values), **values)


def _preset_values(preset: AgentPreset, fields: Iterable[str]) -> dict[str, object]:
    """Return the preset's stored value for each update field it has a column for.

    A field without a column is left out, so it counts as changed.
    ``inherit_default_model`` has no column: it is derived from the sentinel
    model pair, and inheriting presets report their model fields as ``None``,
    the way the read API does.
    """
    columns = sa.inspect(AgentPreset).column_attrs.keys()
    inherits = is_inherited_model(preset.model_name, preset.model_provider)
    # getattr: the names come from the update schema and are checked against
    # the mapped columns first.
    values: dict[str, object] = {}
    for field in fields:
        if field == "inherit_default_model":
            values[field] = inherits
            continue
        if field not in columns:
            continue
        value = getattr(preset, field)
        if field in ("model_name", "model_provider"):
            value = exposed_preset_model_field(value, inherit_default_model=inherits)
        values[field] = value
    return values


class AgentPresetService(BaseWorkspaceService):
    """CRUD operations and helpers for agent presets."""

    service_name = "agent_preset"
    EXECUTION_FIELDS = {
        "instructions",
        "model_name",
        "model_provider",
        "catalog_id",
        "base_url",
        "output_type",
        "actions",
        "namespaces",
        "tool_approvals",
        "tool_tunnels",
        "mcp_integrations",
        "agents",
        "retries",
        "reasoning_effort",
        "enable_internet_access",
    }

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role=role)
        self.skills = SkillBindingService(session, role=self.role)
        self.skill_tools = SkillToolDependencyService(session, role=self.role)
        self.tool_policy = PresetToolPolicyService(session, role=self.role)
        self.resources = PresetResourceBindingService(session, role=self.role)

    async def list_presets(
        self, *, use_in_chat: bool | None = None
    ) -> Sequence[AgentPreset]:
        """Return all agent presets for the current workspace ordered by recency."""

        stmt = (
            select(AgentPreset)
            .where(AgentPreset.workspace_id == self.workspace_id)
            .where(AgentPreset.deleted_at.is_(None))
            .order_by(AgentPreset.created_at.desc())
            .options(selectinload(AgentPreset.tags))
        )
        if use_in_chat is not None:
            stmt = stmt.where(AgentPreset.use_in_chat == use_in_chat)
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def _list_skill_bindings(
        self,
        *,
        binding_model: type[AgentPresetSkill] | type[AgentPresetVersionSkill],
        owner_column: Any,
        owner_id: uuid.UUID,
        follow_skill_heads: bool = False,
    ) -> list[AgentPresetSkillBindingRead]:
        """Return resolved skill bindings for a preset head or immutable version.

        With ``follow_skill_heads`` each binding reports the skill's current
        published version, which is what the preset runs, instead of the
        version recorded on the binding row.
        """

        stmt = select(
            binding_model.skill_id,
            SkillVersion.name,
            SkillVersion.id,
            SkillVersion.version,
        )
        if follow_skill_heads:
            stmt = stmt.join(
                Skill,
                sa.and_(
                    Skill.id == binding_model.skill_id,
                    Skill.workspace_id == binding_model.workspace_id,
                ),
            ).join(SkillVersion, Skill.current_version_id == SkillVersion.id)
        else:
            stmt = stmt.join(
                SkillVersion, binding_model.skill_version_id == SkillVersion.id
            )
        stmt = stmt.where(
            binding_model.workspace_id == self.workspace_id,
            owner_column == owner_id,
        ).order_by(SkillVersion.name.asc(), binding_model.skill_id.asc())
        rows = (await self.session.execute(stmt)).tuples().all()
        return [
            AgentPresetSkillBindingRead(
                skill_id=skill_id,
                skill_name=skill_name,
                skill_version_id=skill_version_id,
                skill_version=skill_version,
            )
            for skill_id, skill_name, skill_version_id, skill_version in rows
            if skill_name is not None
        ]

    async def _list_head_skill_bindings(
        self, preset_id: uuid.UUID
    ) -> list[AgentPresetSkillBindingRead]:
        """Return a preset head's skill bindings at their current published versions."""

        return await self._list_skill_bindings(
            binding_model=AgentPresetSkill,
            owner_column=AgentPresetSkill.preset_id,
            owner_id=preset_id,
            follow_skill_heads=True,
        )

    async def _list_version_skill_bindings(
        self, version_id: uuid.UUID
    ) -> list[AgentPresetSkillBindingRead]:
        """Return exact skill version refs for an immutable preset version."""

        return await self._list_skill_bindings(
            binding_model=AgentPresetVersionSkill,
            owner_column=AgentPresetVersionSkill.preset_version_id,
            owner_id=version_id,
        )

    async def _build_skill_binding_reads(
        self, binding_specs: Sequence[SkillBindingSpec]
    ) -> list[AgentPresetSkillBindingRead]:
        """Build response models for an exact set of Skill bindings."""

        if not binding_specs:
            return []
        stmt = (
            select(
                SkillVersion.skill_id,
                SkillVersion.name,
                SkillVersion.id,
                SkillVersion.version,
            )
            .where(
                SkillVersion.workspace_id == self.workspace_id,
                SkillVersion.id.in_(
                    [binding.skill_version_id for binding in binding_specs]
                ),
            )
            .order_by(SkillVersion.name.asc(), SkillVersion.skill_id.asc())
        )
        rows = (await self.session.execute(stmt)).tuples().all()
        return [
            AgentPresetSkillBindingRead(
                skill_id=skill_id,
                skill_name=skill_name,
                skill_version_id=skill_version_id,
                skill_version=skill_version,
            )
            for skill_id, skill_name, skill_version_id, skill_version in rows
        ]

    @staticmethod
    def _tool_inputs(
        preset: AgentPreset | AgentPresetVersion,
        skill_version_ids: Sequence[uuid.UUID],
    ) -> PresetToolInputs:
        return PresetToolInputs(
            key=preset.id,
            actions=preset.actions or (),
            namespaces=preset.namespaces or (),
            mcp_integrations=preset.mcp_integrations or (),
            tool_approvals=preset.tool_approvals or {},
            skill_version_ids=skill_version_ids,
        )

    @staticmethod
    def _tool_policy_read(
        policy: EffectivePresetTools, resource_tool_count: int
    ) -> AgentPresetToolPolicyRead:
        return AgentPresetToolPolicyRead(
            actions=list(policy.actions),
            skill_actions=list(policy.skill_actions),
            max_tools=config.TRACECAT__AGENT_MAX_TOOLS
            if config.TRACECAT__AGENT_MAX_TOOLS > 0
            else None,
            requires_internet_access=policy.requires_internet_access,
            has_approvals=has_manual_tool_approvals(policy.tool_approvals),
            blocked_tools=[
                PresetToolSourceRead.model_validate(source, from_attributes=True)
                for source in policy.blocked_tools
            ],
            internet_sources=[
                PresetToolSourceRead.model_validate(source, from_attributes=True)
                for source in policy.internet_sources
            ],
            resource_tool_count=resource_tool_count,
        )

    async def resolve_tool_policies(
        self,
        presets: Sequence[AgentPreset] | Sequence[AgentPresetVersion],
        *,
        use_latest_skill_versions: bool = True,
    ) -> dict[uuid.UUID, EffectivePresetTools]:
        """Batch-resolve the same policy used by runtime for API reporting."""
        if not presets:
            return {}
        is_head = isinstance(presets[0], AgentPreset)
        binding = AgentPresetSkill if is_head else AgentPresetVersionSkill
        owner = (
            AgentPresetSkill.preset_id
            if is_head
            else AgentPresetVersionSkill.preset_version_id
        )
        version_id = (
            Skill.current_version_id
            if use_latest_skill_versions
            else binding.skill_version_id
        )
        stmt = (
            select(owner, SkillVersion.id)
            .select_from(binding)
            .join(
                Skill,
                sa.and_(
                    Skill.id == binding.skill_id,
                    Skill.workspace_id == binding.workspace_id,
                ),
            )
            .join(
                SkillVersion,
                sa.and_(
                    SkillVersion.workspace_id == binding.workspace_id,
                    SkillVersion.skill_id == binding.skill_id,
                    SkillVersion.id == version_id,
                ),
            )
            .where(
                binding.workspace_id == self.workspace_id,
                owner.in_([preset.id for preset in presets]),
            )
            .order_by(owner, binding.skill_id)
        )
        ids: dict[uuid.UUID, list[uuid.UUID]] = {}
        for owner_id, skill_version_id in (
            await self.session.execute(with_deleted(stmt))
        ).tuples():
            if skill_version_id is not None:
                ids.setdefault(owner_id, []).append(skill_version_id)
        return await self.tool_policy.resolve_many(
            [self._tool_inputs(preset, ids.get(preset.id, [])) for preset in presets]
        )

    async def resolve_preset_tool_policy(
        self, version: AgentPresetVersion, *, use_latest_skill_versions: bool = True
    ) -> EffectivePresetTools:
        return (
            await self.resolve_tool_policies(
                [version], use_latest_skill_versions=use_latest_skill_versions
            )
        )[version.id]

    @staticmethod
    def _validate_effective_tool_count(
        policy: EffectivePresetTools,
        resource_bindings: Sequence[ResourceBinding],
    ) -> None:
        max_tools = config.TRACECAT__AGENT_MAX_TOOLS
        tool_count = len(policy.actions) + resource_tool_count(resource_bindings)
        if max_tools > 0 and tool_count > max_tools:
            raise TracecatValidationError(
                f"Cannot request more than {max_tools} tools",
                detail={
                    "code": "agent_tool_limit_exceeded",
                    "tool_count": tool_count,
                    "max_tools": max_tools,
                },
            )

    async def preview_tool_policy(
        self, params: AgentPresetToolPolicyPreview
    ) -> AgentPresetToolPolicyRead:
        bindings = [
            AgentPresetSkillBindingBase(skill_id=skill_id)
            for skill_id in params.skill_ids
        ]
        await self.skills.validate_binding_inputs(bindings)
        specs = await self._binding_specs_from_inputs(bindings, for_update=False)
        if params.actions:
            await self._validate_actions(params.actions)
        inputs = PresetToolInputs(
            key=uuid.uuid4(),
            actions=params.actions,
            namespaces=params.namespaces,
            mcp_integrations=params.mcp_integrations,
            tool_approvals=params.tool_approvals,
            skill_version_ids=[spec.skill_version_id for spec in specs],
        )
        metadata = await self.skill_tools.load_metadata(
            inputs.skill_version_ids, mcp_integration_ids=inputs.mcp_integrations
        )
        self._select_mcp_integrations(
            inputs.mcp_integrations, list(metadata.integrations.values())
        )
        policy = await self.tool_policy.resolve(inputs, metadata)
        resource_bindings = merge_resource_bindings(
            params.resource_bindings,
            await self.resources.skill_bindings(inputs.skill_version_ids),
        )
        # Over-limit drafts still preview so the picker can show counts; saves enforce.
        return self._tool_policy_read(policy, resource_tool_count(resource_bindings))

    async def list_channel_tools(
        self, preset_id: uuid.UUID
    ) -> AgentPresetChannelToolsRead:
        """Tools the agent's channel connections grant, as plugins describe them.

        Raises:
            TracecatNotFoundError: If the preset is not in this workspace.
        """
        if await self.get_preset(preset_id) is None:
            raise TracecatNotFoundError(f"Agent preset with ID '{preset_id}' not found")
        plugin_groups = await agent_plugin_tools(self.role, preset_id)
        return AgentPresetChannelToolsRead(
            groups=[
                AgentPresetChannelToolGroup(
                    provider=group.provider,
                    title=group.title,
                    label=group.label,
                    tools=[
                        AgentPresetChannelTool(
                            name=tool.name,
                            title=tool.title,
                            description=tool.definition.description,
                            requires_approval=tool.requires_approval,
                        )
                        for tool in group.tools
                    ],
                    supersedes=list(group.supersedes),
                )
                for group in plugin_groups.groups
            ],
            failed_plugins=list(plugin_groups.failed_plugins),
        )

    async def build_preset_list_reads(
        self, presets: Sequence[AgentPreset]
    ) -> list[AgentPresetReadMinimal]:
        policies = await self.resolve_tool_policies(presets)
        skill_ids = await self._list_head_skill_ids(presets)
        supports_subagent_approvals = subagent_approvals_available()
        return [
            build_agent_preset_read_minimal(
                preset, supports_subagent_approvals=supports_subagent_approvals
            ).model_copy(
                update={
                    "tool_summary": build_agent_preset_tool_summary(
                        policies[preset.id]
                    ),
                    "skill_ids": skill_ids.get(preset.id, []),
                    "capabilities": _agent_preset_capabilities(
                        agents_config=preset.agents,
                        tool_approvals=policies[preset.id].tool_approvals,
                        enable_internet_access=preset.enable_internet_access
                        or policies[preset.id].requires_internet_access,
                    ),
                    "current_version_subagent_eligibility": build_subagent_eligibility(
                        agents_config=preset.agents,
                        tool_approvals=policies[preset.id].tool_approvals,
                        supports_subagent_approvals=supports_subagent_approvals,
                    ),
                }
            )
            for preset in presets
        ]

    async def _list_head_skill_ids(
        self, presets: Sequence[AgentPreset]
    ) -> dict[uuid.UUID, list[uuid.UUID]]:
        """Batch-load the skill IDs bound to each preset head."""
        if not presets:
            return {}
        stmt = (
            select(AgentPresetSkill.preset_id, AgentPresetSkill.skill_id)
            .where(
                AgentPresetSkill.workspace_id == self.workspace_id,
                AgentPresetSkill.preset_id.in_([preset.id for preset in presets]),
            )
            .order_by(AgentPresetSkill.skill_id)
        )
        ids: dict[uuid.UUID, list[uuid.UUID]] = {}
        for preset_id, skill_id in (await self.session.execute(stmt)).tuples():
            ids.setdefault(preset_id, []).append(skill_id)
        return ids

    async def build_preset_read(self, preset: AgentPreset) -> AgentPresetRead:
        """Build the response model for a preset."""

        policy = (await self.resolve_tool_policies([preset]))[preset.id]
        agents = AgentSubagentsConfig.model_validate(preset.agents)
        skills = await self._list_head_skill_bindings(preset.id)
        # The head always matches its current version's execution fields.
        resources = await self.resources.read_bound_resources(
            preset.current_version_id, skills, preset.tool_approvals
        )
        return AgentPresetRead(
            id=preset.id,
            workspace_id=preset.workspace_id,
            name=preset.name,
            use_in_chat=preset.use_in_chat,
            slug=preset.slug,
            description=preset.description,
            current_version_id=preset.current_version_id,
            folder_id=preset.folder_id,
            instructions=preset.instructions,
            # The read model derives inherit_default_model from the stored pair.
            model_name=preset.model_name,
            model_provider=preset.model_provider,
            catalog_id=preset.catalog_id,
            base_url=preset.base_url,
            output_type=cast(OutputType | None, preset.output_type),
            actions=preset.actions,
            namespaces=preset.namespaces,
            tool_approvals=resources.tool_approvals,
            tool_tunnels=preset.tool_tunnels,
            mcp_integrations=preset.mcp_integrations,
            agents=agents,
            retries=preset.retries,
            reasoning_effort=preset.reasoning_effort,
            enable_internet_access=preset.enable_internet_access
            or policy.requires_internet_access,
            tool_policy=self._tool_policy_read(policy, resources.tool_count),
            created_at=preset.created_at,
            updated_at=preset.updated_at,
            skills=skills,
            resource_bindings=resources.bindings,
            skill_resource_bindings=resources.skill_bindings,
            context_window_warning=await self._preset_context_window_warning(
                catalog_id=preset.catalog_id,
                model_provider=preset.model_provider,
                model_name=preset.model_name,
            ),
        )

    async def build_version_read(
        self, version: AgentPresetVersion
    ) -> AgentPresetVersionRead:
        """Build the response model for an immutable preset version."""

        policy = await self.resolve_preset_tool_policy(
            version, use_latest_skill_versions=False
        )
        agents = AgentSubagentsConfig.model_validate(version.agents)
        skills = await self._list_version_skill_bindings(version.id)
        resources = await self.resources.read_bound_resources(
            version.id, skills, version.tool_approvals
        )
        return AgentPresetVersionRead(
            id=version.id,
            preset_id=version.preset_id,
            workspace_id=version.workspace_id,
            version=version.version,
            instructions=version.instructions,
            # The read model derives inherit_default_model from the stored pair.
            model_name=version.model_name,
            model_provider=version.model_provider,
            catalog_id=version.catalog_id,
            base_url=version.base_url,
            output_type=cast(OutputType | None, version.output_type),
            actions=version.actions,
            namespaces=version.namespaces,
            tool_approvals=resources.tool_approvals,
            tool_tunnels=version.tool_tunnels,
            mcp_integrations=version.mcp_integrations,
            agents=agents,
            retries=version.retries,
            reasoning_effort=version.reasoning_effort,
            enable_internet_access=version.enable_internet_access
            or policy.requires_internet_access,
            tool_policy=self._tool_policy_read(policy, resources.tool_count),
            capabilities=_agent_preset_capabilities(
                agents_config=agents,
                tool_approvals=policy.tool_approvals,
                enable_internet_access=version.enable_internet_access
                or policy.requires_internet_access,
            ),
            subagent_eligibility=build_subagent_eligibility(
                agents_config=agents,
                tool_approvals=policy.tool_approvals,
                supports_subagent_approvals=subagent_approvals_available(),
            ),
            created_at=version.created_at,
            updated_at=version.updated_at,
            skills=skills,
            restore_skills=await self._build_skill_binding_reads(
                await self._current_skill_bindings_for_version(
                    version.id,
                    for_update=False,
                )
            ),
            resource_bindings=resources.bindings,
            skill_resource_bindings=resources.skill_bindings,
            context_window_warning=await self._preset_context_window_warning(
                catalog_id=version.catalog_id,
                model_provider=version.model_provider,
                model_name=version.model_name,
            ),
        )

    @require_scope("agent:create")
    @audit_log(resource_type="agent_preset", action="create")
    async def create_preset(self, params: AgentPresetCreate) -> AgentPreset:
        """Create a new agent preset scoped to the current workspace."""
        await hold_for_customer_write(self.session, self.workspace_id)
        try:
            return await self._create_preset(params)
        except IntegrityError as exc:
            await self.session.rollback()
            if not is_unique_violation(exc, "uq_agent_preset_workspace_slug_active"):
                raise
            raise TracecatValidationError(
                "Agent preset slug is already in use for this workspace"
            ) from exc

    async def _create_preset(self, params: AgentPresetCreate) -> AgentPreset:
        slug = await self._normalize_and_validate_slug(
            proposed_slug=params.slug,
            fallback_name=params.name,
        )
        if params.actions:
            await self._validate_actions(params.actions)
        await self.load_selected_mcp_integrations(params.mcp_integrations)
        if params.skills:
            await self.skills.validate_binding_inputs(
                params.skills,
                for_update=True,
            )
        resource_bindings = params.resource_bindings or []
        await self.resources.validate(resource_bindings)
        if params.inherit_default_model:
            ensure_model_inheritance_enabled()
        catalog_entry: AgentCatalog | None = None
        if not params.inherit_default_model and params.catalog_id is not None:
            catalog_entry = await self._get_enabled_catalog_entry(params.catalog_id)
        if params.inherit_default_model:
            model_name = model_provider = INHERITED_MODEL_SENTINEL
        elif catalog_entry is not None:
            model_name = catalog_entry.model_name
            model_provider = catalog_entry.model_provider
        else:
            model_name = params.model_name or INHERITED_MODEL_SENTINEL
            model_provider = params.model_provider or INHERITED_MODEL_SENTINEL
        preset = AgentPreset(
            workspace_id=self.workspace_id,
            slug=slug,
            name=params.name,
            description=params.description,
            use_in_chat=params.use_in_chat,
            instructions=params.instructions,
            model_name=model_name,
            model_provider=model_provider,
            catalog_id=None if params.inherit_default_model else params.catalog_id,
            base_url=None if params.inherit_default_model else params.base_url,
            output_type=params.output_type,
            actions=params.actions,
            namespaces=params.namespaces,
            tool_approvals=params.tool_approvals,
            tool_tunnels=params.tool_tunnels,
            mcp_integrations=params.mcp_integrations,
            agents=AgentSubagentsConfig().model_dump(mode="json"),
            reasoning_effort=params.reasoning_effort,
            enable_internet_access=params.enable_internet_access,
            retries=params.retries,
        )
        self.session.add(preset)
        await self.session.flush()
        preset.agents = await self._resolve_preset_subagent_configs(
            params.agents,
            parent_preset_id=preset.id,
            parent_slug=slug,
        )
        binding_specs = []
        if params.skills is not None:
            binding_specs = await self._binding_specs_from_inputs(
                params.skills,
                for_update=True,
            )
            await self._replace_head_skill_bindings(
                preset.id,
                params.skills,
                binding_specs=binding_specs,
            )
        if params.tool_tunnels:
            preset.tool_tunnels = await self._validated_tool_tunnels(
                params.tool_tunnels,
                granted=await self._granted_actions(
                    self._tool_inputs(
                        preset, [spec.skill_version_id for spec in binding_specs]
                    )
                ),
            )
        if preset.tool_approvals:
            preset.tool_approvals = await self.resources.without_stale_rules(
                preset.tool_approvals,
                resource_bindings,
                [spec.skill_version_id for spec in binding_specs],
            )
        await self.publish_preset_head(preset, resource_bindings=resource_bindings)
        await self.session.commit()
        await self.session.refresh(preset)
        return preset

    async def _validated_tool_tunnels(
        self, tool_tunnels: Mapping[str, str], *, granted: Collection[str]
    ) -> dict[str, str] | None:
        """Keep tunnels for granted tools, then check they name registry actions
        and workspace tunnels.

        Pruning comes first so a stale map never fails a save on tunnels the
        agent no longer uses, e.g. after losing the tunnels entitlement.
        """
        if mcp_tools := sorted(
            name for name in tool_tunnels if name.startswith(("mcp.", "mcp__"))
        ):
            raise TracecatValidationError(
                "Tunnels for MCP tools are set on the MCP integration, not per tool: "
                f"{mcp_tools}"
            )
        if (kept := granted_tool_tunnels(tool_tunnels, granted=granted)) is None:
            return None
        await self._validate_actions(list(kept))
        if not await is_org_entitled(
            self.session, self.organization_id, Entitlement.TUNNELS
        ):
            raise TracecatValidationError(
                "Tunnels are not available on your current plan"
            )
        names = set(kept.values())
        result = await self.session.execute(
            select(WorkspaceTunnel.name).where(
                WorkspaceTunnel.workspace_id == self.workspace_id,
                WorkspaceTunnel.name.in_(names),
            )
        )
        if missing := names - set(result.scalars().all()):
            raise TracecatValidationError(
                f"Tunnels not found in this workspace: {sorted(missing)}"
            )
        return kept

    async def _granted_actions(self, inputs: PresetToolInputs) -> set[str]:
        """Registry actions the agent exposes: authored and skill-granted actions
        that pass the namespace filter, as the runtime builds them."""
        policy = (await self.tool_policy.resolve_many([inputs]))[inputs.key]
        return set(policy.actions)

    async def _validate_actions(self, actions: list[str]) -> None:
        """Validate that all actions are in the registry index."""
        actions_set = set(actions)
        registry_service = RegistryActionsService(self.session, role=self.role)
        index_entries = await registry_service.list_actions_from_index(
            include_keys=actions_set
        )
        available_identifiers = {
            f"{entry.namespace}.{entry.name}" for entry, _ in index_entries
        }
        if missing_actions := actions_set - available_identifiers:
            raise TracecatValidationError(
                f"{len(missing_actions)} actions were not found in the registry: {sorted(missing_actions)}"
            )

    async def _preset_context_window_warning(
        self,
        *,
        catalog_id: uuid.UUID | None,
        model_provider: str | None,
        model_name: str | None,
    ) -> ModelContextWindowWarning | None:
        """Return an advisory warning if the preset's selected model is below the minimum."""
        if (
            not model_name
            or not model_provider
            or INHERITED_MODEL_SENTINEL in (model_name, model_provider)
        ):
            return None
        [facts] = await query_selected_model_facts(
            self.session,
            org_id=self.organization_id,
            selections=[ModelSelection(catalog_id, model_provider, model_name)],
        )
        return get_context_window_warning(model_name, facts)

    async def _get_enabled_catalog_entry(self, catalog_id: uuid.UUID) -> AgentCatalog:
        """Return an org-visible catalog row after validating workspace access."""
        access_service = AgentModelAccessService(session=self.session, role=self.role)
        if not await access_service.is_catalog_enabled(
            catalog_id,
            workspace_id=self.workspace_id,
        ):
            raise TracecatValidationError(
                f"Catalog entry {catalog_id} is not enabled for this workspace"
            )
        stmt = select(AgentCatalog).where(
            AgentCatalog.id == catalog_id,
            sa.or_(
                AgentCatalog.organization_id.is_(None),
                AgentCatalog.organization_id == self.organization_id,
            ),
        )
        catalog_entry = (await self.session.execute(stmt)).scalar_one_or_none()
        if catalog_entry is None:
            raise TracecatValidationError(
                f"Catalog entry {catalog_id} is not enabled for this workspace"
            )
        return catalog_entry

    @require_scope("agent:update")
    @audit_log(resource_type="agent_preset", action="update")
    async def update_preset(
        self, preset: AgentPreset, params: AgentPresetUpdate
    ) -> AgentPreset:
        """Update an existing preset.

        On a managed preset only ``skills`` may change, and only by adding or
        removing the customer's own skills.
        """
        # Takes the shared ownership lock, as rollouts take it exclusively.
        managed = (
            self.workspace_id is not None
            and not bypass_active()
            and await is_managed(
                self.session,
                workspace_id=self.workspace_id,
                resource_type=SyncResourceType.AGENT_PRESET,
                local_id=preset.id,
            )
        )
        if managed:
            # Compare against the preset as it is now, not as the caller
            # loaded it. The shared ownership lock is held, so no rollout is
            # writing it; a plain re-read is enough, and taking no row lock
            # here keeps the service's skill-then-preset lock order.
            await self.session.refresh(preset)
        params = resolve_legacy_enable_thinking(params, preset.reasoning_effort)
        fields_set = set(params.model_fields_set)
        if managed:
            # The agent builder sends the whole form back on save, so only
            # fields whose value changed count against a managed preset.
            fields_set = changed_fields(
                params.model_dump(exclude_unset=True, exclude={"skills", "agents"}),
                await self._effective_values(
                    preset, params.model_fields_set - {"skills", "agents"}
                ),
            ) | ({"skills"} & params.model_fields_set)
            # Stored subagents carry derived version details the form omits.
            if "agents" in params.model_fields_set and (
                self._subagent_declarations(params.agents)
                != self._subagent_declarations(preset.agents)
            ):
                fields_set.add("agents")
        await ensure_preset_update_allowed(
            self.session,
            workspace_id=self.workspace_id,
            preset_id=preset.id,
            fields_set=fields_set,
            requested_skill_ids=(
                [binding.skill_id for binding in params.skills or []]
                if "skills" in params.model_fields_set
                else None
            ),
        )
        try:
            return await self._update_preset(
                preset,
                params,
                locked_values=(
                    await self._effective_values(preset, _MANAGED_DERIVED_FIELDS)
                    if managed
                    else None
                ),
            )
        except IntegrityError as exc:
            await self.session.rollback()
            if not is_unique_violation(exc, "uq_agent_preset_workspace_slug_active"):
                raise
            raise TracecatValidationError(
                "Agent preset slug is already in use for this workspace"
            ) from exc

    async def _effective_values(
        self, preset: AgentPreset, fields: Iterable[str]
    ) -> dict[str, object]:
        """The preset's values for ``fields`` as the read API reports them.

        The read API reports internet access as on when the tool policy
        forces it, so a form resends that value even when the stored flag is
        off. It also hides resource tool rules for tools no binding generates.
        """
        values = _preset_values(preset, fields)
        if preset.tool_approvals and "tool_approvals" in values:
            skills = await self._list_head_skill_bindings(preset.id)
            values["tool_approvals"] = await self.resources.without_stale_rules(
                preset.tool_approvals,
                await self.resources.for_version(preset.current_version_id),
                [skill.skill_version_id for skill in skills],
            )
        if "enable_internet_access" in values:
            policy = (await self.resolve_tool_policies([preset]))[preset.id]
            values["enable_internet_access"] = (
                preset.enable_internet_access or policy.requires_internet_access
            )
        return values

    async def _update_preset(
        self,
        preset: AgentPreset,
        params: AgentPresetUpdate,
        *,
        locked_values: Mapping[str, object] | None = None,
    ) -> AgentPreset:
        set_fields = params.model_dump(
            exclude_unset=True, exclude={"skills", "resource_bindings"}
        )
        execution_changed = False
        resource_bindings: list[ResourceBinding] | None = None
        if "resource_bindings" in params.model_fields_set:
            requested = params.resource_bindings or []
            current = await self.resources.for_version(preset.current_version_id)
            await self.resources.validate(requested, current=current)
            if set(requested) != set(current):
                resource_bindings = requested
                execution_changed = True
        requested_skills = None
        if "skills" in params.model_fields_set:
            requested_skills = params.skills or []
            validate_no_duplicate_skill_ids(
                [binding.skill_id for binding in requested_skills]
            )
        current_specs, publish_specs = await self._lock_update_skill_bindings(
            preset, params
        )

        # Handle name first as it may be needed for slug fallback
        if "name" in set_fields:
            preset.name = set_fields.pop("name")

        # Handle slug with validation
        if "slug" in set_fields:
            preset.slug = await self._normalize_and_validate_slug(
                proposed_slug=set_fields.pop("slug"),
                fallback_name=preset.name,
                exclude_id=preset.id,
            )

        # Validate actions if provided
        if "actions" in set_fields:
            # Select in RegistryAction actions that are in the list of actions
            if actions := set_fields.pop("actions"):
                await self._validate_actions(actions)
            # If we reach this point, all actions are valid or was empty
            if preset.actions != actions:
                preset.actions = actions
                execution_changed = True

        if "mcp_integrations" in set_fields:
            mcp_integrations = set_fields.pop("mcp_integrations")
            await self.load_selected_mcp_integrations(mcp_integrations)
            if preset.mcp_integrations != mcp_integrations:
                preset.mcp_integrations = mcp_integrations
                execution_changed = True

        if "agents" in set_fields:
            agents = await self._resolve_preset_subagent_configs(
                set_fields.pop("agents"),
                parent_preset_id=preset.id,
                parent_slug=preset.slug,
            )
            if self._subagent_declarations(preset.agents) != (
                self._subagent_declarations(agents)
            ):
                preset.agents = agents
                execution_changed = True

        if requested_skills is not None and current_specs != publish_specs:
            await self._replace_head_skill_bindings(
                preset.id,
                requested_skills,
                binding_specs=publish_specs,
            )
            execution_changed = True
        # inherit_default_model has no column; the sentinel pair stores it.
        currently_inherits = is_inherited_model(
            preset.model_name, preset.model_provider
        )
        requested_inherit = set_fields.pop("inherit_default_model", None)
        target_inherit = (
            currently_inherits if requested_inherit is None else requested_inherit
        )
        model_fields_provided = any(
            set_fields.get(field) is not None
            for field in ("model_name", "model_provider", "catalog_id", "base_url")
        )
        if target_inherit:
            if not currently_inherits:
                ensure_model_inheritance_enabled()
            if model_fields_provided:
                raise TracecatValidationError(
                    "Cannot set model fields while inherit_default_model is true; "
                    "set inherit_default_model to false to pin an explicit model",
                    detail={"code": "inherit_default_model_conflict"},
                )
            set_fields["model_name"] = INHERITED_MODEL_SENTINEL
            set_fields["model_provider"] = INHERITED_MODEL_SENTINEL
            set_fields["catalog_id"] = None
            set_fields["base_url"] = None
        else:
            effective_catalog_id = None
            catalog_entry: AgentCatalog | None = None
            if "catalog_id" in set_fields:
                effective_catalog_id = set_fields["catalog_id"]
            elif "model_name" in set_fields or "model_provider" in set_fields:
                effective_catalog_id = preset.catalog_id
            if effective_catalog_id is not None:
                catalog_entry = await self._get_enabled_catalog_entry(
                    effective_catalog_id
                )
                set_fields["model_name"] = catalog_entry.model_name
                set_fields["model_provider"] = catalog_entry.model_provider
            existing_model_name = exposed_preset_model_field(
                preset.model_name, inherit_default_model=currently_inherits
            )
            existing_model_provider = exposed_preset_model_field(
                preset.model_provider, inherit_default_model=currently_inherits
            )
            final_model_name = set_fields.get("model_name", existing_model_name)
            final_model_provider = set_fields.get(
                "model_provider", existing_model_provider
            )
            if (
                not final_model_name
                or not final_model_provider
                or final_model_name == INHERITED_MODEL_SENTINEL
                or final_model_provider == INHERITED_MODEL_SENTINEL
            ):
                raise TracecatValidationError(
                    "model_name and model_provider (or catalog_id) are required "
                    "when inherit_default_model is false",
                    detail={"code": "preset_model_required"},
                )

        if set_fields.get("tool_tunnels") or (
            "tool_tunnels" not in set_fields and preset.tool_tunnels
        ):
            granted = await self._granted_actions(
                dataclasses.replace(
                    self._tool_inputs(
                        preset, [binding.skill_version_id for binding in publish_specs]
                    ),
                    namespaces=set_fields.get("namespaces", preset.namespaces) or (),
                )
            )
            if tool_tunnels := set_fields.get("tool_tunnels"):
                set_fields["tool_tunnels"] = await self._validated_tool_tunnels(
                    tool_tunnels, granted=granted
                )
            elif preset.tool_tunnels:
                kept = granted_tool_tunnels(preset.tool_tunnels, granted=granted)
                if kept != preset.tool_tunnels:
                    set_fields["tool_tunnels"] = kept

        # A managed preset's rules belong to its package.
        if locked_values is None:
            approvals = set_fields.get("tool_approvals", preset.tool_approvals) or {}
            pruned = await self.resources.without_stale_rules(
                approvals,
                resource_bindings
                if resource_bindings is not None
                else await self.resources.for_version(preset.current_version_id),
                [binding.skill_version_id for binding in publish_specs],
            )
            if pruned != approvals:
                set_fields["tool_approvals"] = pruned

        policy = (
            await self.tool_policy.resolve_many(
                [
                    self._tool_inputs(
                        preset, [binding.skill_version_id for binding in publish_specs]
                    )
                ]
            )
        )[preset.id]
        if policy.requires_internet_access:
            set_fields["enable_internet_access"] = True
        if locked_values is not None and any(
            field in set_fields and set_fields[field] != locked_values[field]
            for field in _MANAGED_DERIVED_FIELDS
        ):
            # A customer skill can force these on, but they belong to the
            # package; a later rollout would silently undo them.
            raise TracecatValidationError(
                "These skills would change the managed preset's internet access "
                "or tool tunnels. Detach the preset to use them."
            )

        # Update remaining fields
        for field, value in set_fields.items():
            if getattr(preset, field) != value:
                if field in self.EXECUTION_FIELDS:
                    execution_changed = True
                setattr(preset, field, value)

        self.session.add(preset)
        if execution_changed:
            await self.publish_preset_head(
                preset,
                preset_locked=True,
                binding_specs=publish_specs,
                resource_bindings=resource_bindings,
            )
        await self.session.commit()
        await self.session.refresh(preset)
        return preset

    async def _lock_update_skill_bindings(
        self, preset: AgentPreset, params: AgentPresetUpdate
    ) -> tuple[list[SkillBindingSpec], list[SkillBindingSpec]]:
        """Lock and validate every Skill that this update will publish.

        A waiting update can discover new membership after locking the parent.
        Roll back that lock attempt before retrying so Skills always precede
        presets in the lock order, including newly observed dependencies.
        """
        requested_ids = (
            {binding.skill_id for binding in params.skills or []}
            if "skills" in params.model_fields_set
            else None
        )
        while True:
            observed = await self._get_head_skill_binding_specs(preset.id)
            observed_ids = {binding.skill_id for binding in observed}
            async with self.session.begin_nested() as attempt:
                locked = await self._current_skill_binding_specs(
                    sorted(observed_ids | (requested_ids or set()), key=str),
                    for_update=True,
                )
                if "agents" in params.model_fields_set:
                    await self._lock_preset_update_dependencies(
                        preset.id, params.agents
                    )
                else:
                    await self._lock_preset_row(preset.id)
                current = await self._get_head_skill_binding_specs(preset.id)
                selected_ids = (
                    requested_ids
                    if requested_ids is not None
                    else {binding.skill_id for binding in current}
                )
                locked_by_id = {binding.skill_id: binding for binding in locked}
                if not selected_ids.issubset(locked_by_id):
                    await attempt.rollback()
                    continue
                await self.session.refresh(preset)
                return current, [
                    locked_by_id[skill_id] for skill_id in sorted(selected_ids, key=str)
                ]

    @staticmethod
    def _subagent_declarations(
        agents: AgentSubagentsConfig | dict[str, Any] | None,
    ) -> list[tuple[uuid.UUID | str, str | None, str | None, int | None]]:
        """Return authored topology without derived child-version metadata."""

        config = AgentSubagentsConfig.model_validate({} if agents is None else agents)
        return [
            (
                ref.preset_id
                if isinstance(ref, ResolvedAttachedSubagentRef)
                else ref.preset,
                ref.name,
                ref.description,
                ref.max_turns,
            )
            for ref in config.subagents
        ]

    async def _require_no_platform_channel_install(self, preset_id: uuid.UUID) -> None:
        """A platform app install answers every unrouted channel with its default agent, so
        losing it would silence the install. Only a live install counts."""
        install_id = await self.session.scalar(
            select(AgentChannelBot.id)
            .where(
                AgentChannelBot.workspace_id == self.workspace_id,
                AgentChannelBot.agent_preset_id == preset_id,
                is_live_platform_install(),
            )
            .limit(1)
        )
        if install_id is not None:
            raise TracecatValidationError(
                "This agent is the default agent of an installed Tracecat channel app;"
                " make another agent the default before deleting this one"
            )

    async def _require_no_response_action(self, preset_id: uuid.UUID) -> None:
        """Refuse to delete an agent a response action runs, reverts or checks with.

        Raises:
            TracecatConflictError: With the response action refs in ``detail``.
        """
        refs = await self.session.scalars(
            select(ResponseAction.ref)
            .where(
                ResponseAction.workspace_id == self.workspace_id,
                sa.or_(
                    ResponseAction.agent_preset_id == preset_id,
                    ResponseAction.revert_agent_preset_id == preset_id,
                    ResponseAction.check_agent_preset_id == preset_id,
                ),
            )
            .order_by(ResponseAction.ref)
        )
        if referenced_by := list(refs.all()):
            raise TracecatConflictError(
                f"Agent is used by response actions: {', '.join(referenced_by)}",
                detail={
                    "code": "referenced_by_response_action",
                    "referenced_by": referenced_by,
                },
            )

    @require_scope("agent:delete")
    @audit_log(resource_type="agent_preset", action="delete")
    async def delete_preset(
        self,
        preset: AgentPreset,
    ) -> None:
        """Delete a preset and permanently unlink it from heads and history.

        Raises:
            TracecatConflictError: If a response action uses the preset.
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.AGENT_PRESET,
            local_id=preset.id,
        )
        # Saves lock parents and children in UUID order. Take the same order
        # before changing parent JSONB, including parents in the recycle bin.
        await self.session.execute(
            with_deleted(
                select(AgentPreset.id)
                .where(AgentPreset.workspace_id == self.workspace_id)
                .order_by(AgentPreset.id)
                .with_for_update()
            )
        )
        await self._lock_preset_row(preset.id)
        await self._require_no_platform_channel_install(preset.id)
        await self._require_no_response_action(preset.id)
        channel_service = AgentChannelService(self.session, role=self.role)
        await channel_service.deactivate_tokens_for_preset(preset.id)
        for model in (AgentPreset, AgentPresetVersion):
            # Version configuration is otherwise immutable. Deletion is the
            # deliberate exception: restoring a version cannot restore a link.
            refs = (
                func.jsonb_array_elements(model.agents["subagents"])
                .table_valued(sa.column("ref", JSONB), with_ordinality="ordinal")
                .render_derived(name="refs")
            )
            remaining = (
                select(
                    func.coalesce(
                        func.jsonb_agg(aggregate_order_by(refs.c.ref, refs.c.ordinal)),
                        sa.cast([], JSONB),
                    )
                )
                .where(refs.c.ref["preset_id"].astext.is_distinct_from(str(preset.id)))
                .correlate(model.__table__)
                .scalar_subquery()
            )
            stmt = (
                sa.update(model)
                .where(
                    model.workspace_id == self.workspace_id,
                    model.agents.contains(
                        {"subagents": [{"preset_id": str(preset.id)}]}
                    ),
                )
                .values(
                    agents=func.jsonb_set(
                        model.agents,
                        sa.cast(["subagents"], sa.ARRAY(sa.Text)),
                        remaining,
                    )
                )
                .returning(model)
            )
            # Refresh loaded snapshots as well as the database rows.
            result = await self.session.scalars(
                sa.select(model)
                .from_statement(stmt)
                .execution_options(populate_existing=True)
            )
            result.all()
        preset.deleted_at = datetime.now(UTC)
        self.session.add(preset)
        await self.session.execute(
            sa.update(Workspace)
            .where(
                Workspace.id == self.workspace_id,
                Workspace.default_agent_preset_id == preset.id,
            )
            .values(default_agent_preset_id=None)
        )
        # Soft delete skips the binding's ON DELETE CASCADE.
        removed_binding_ids = (
            await self.session.scalars(
                sa.delete(AgentProviderKeyBinding)
                .where(AgentProviderKeyBinding.preset_id == preset.id)
                .returning(AgentProviderKeyBinding.id)
            )
        ).all()
        await self.session.commit()
        await self._audit_removed_bindings(removed_binding_ids)

    async def _audit_removed_bindings(self, binding_ids: Sequence[uuid.UUID]) -> None:
        """Record each provider key binding a preset delete removed, after commit."""
        for binding_id in binding_ids:
            try:
                async with AuditService.with_session(
                    role=self.role, session=self.session
                ) as audit_service:
                    await audit_service.create_event(
                        resource_type="agent_provider_key_binding",
                        action="delete",
                        resource_id=binding_id,
                    )
            except Exception as exc:
                logger.warning(
                    "Failed to audit a provider key binding removed with its preset",
                    binding_id=str(binding_id),
                    error_type=type(exc).__name__,
                )

    async def resolve_agent_preset_config(
        self,
        *,
        preset_id: uuid.UUID | None = None,
        slug: str | None = None,
        preset_version_id: uuid.UUID | None = None,
        preset_version: int | None = None,
        resolve_dependencies_from_heads: bool = True,
        include_deleted: bool = False,
        prune_tool_tunnels: bool = True,
        environment: str = DEFAULT_SECRETS_ENVIRONMENT,
        resolve_subagents: bool = True,
    ) -> AgentConfig:
        """Get an agent configuration from a preset by ID or slug with MCP integrations resolved.

        ``prune_tool_tunnels=False`` keeps the version's whole tool tunnel map
        for callers that change the actions afterwards and prune themselves.
        ``resolve_subagents=False`` skips child head resolution when the caller
        resolves subagent configs in its own preparation step immediately after.
        """
        version = await self.resolve_agent_preset_version(
            preset_id=preset_id,
            slug=slug,
            preset_version_id=preset_version_id,
            preset_version=preset_version,
            include_deleted=include_deleted,
        )
        config = await self._version_to_agent_config(
            version,
            prune_tool_tunnels=prune_tool_tunnels,
            resolve_dependencies_from_heads=resolve_dependencies_from_heads,
            environment=environment,
            resolve_subagents=resolve_subagents,
        )
        # Runtime only: stored presets keep the retired model.
        if replacement := await AgentCatalogService(
            self.session
        ).resolve_model_replacement(
            role=self.role,
            model_provider=config.model_provider,
            model_name=config.model_name,
            catalog_id=config.catalog_id,
        ):
            config = dataclasses.replace(config, **replacement.selection_update())
        return config

    async def resolve_agent_preset_version(
        self,
        *,
        preset_id: uuid.UUID | None = None,
        slug: str | None = None,
        preset_version_id: uuid.UUID | None = None,
        preset_version: int | None = None,
        include_deleted: bool = False,
    ) -> AgentPresetVersion:
        """Resolve a preset version from logical preset identity and optional pin."""
        if preset_id is None and slug is None and preset_version_id is None:
            raise ValueError(
                "Either preset_id, slug, or preset_version_id must be provided"
            )
        preset: AgentPreset | None = None
        if preset_id is not None:
            preset = await self.get_preset(preset_id, include_deleted=include_deleted)
        elif slug is not None:
            preset = await self.get_preset_by_slug(
                slug,
                include_deleted=include_deleted,
            )

        if preset is None and (preset_id is not None or slug is not None):
            detail = slug if slug is not None else str(preset_id)
            raise TracecatNotFoundError(f"Agent preset '{detail}' not found")

        if preset_version_id is not None:
            version = (
                await self.get_version(preset_version_id)
                if include_deleted
                else await self.get_active_version(version_id=preset_version_id)
            )
            if version is None:
                raise TracecatNotFoundError(
                    f"Agent preset version with ID '{preset_version_id}' not found"
                )
            if preset is not None and version.preset_id != preset.id:
                raise TracecatValidationError(
                    "Preset version does not belong to the selected preset"
                )
            return version

        if preset is None:
            raise TracecatNotFoundError("Agent preset not found")

        # ``preset_version`` is retained as a compatibility-only input for old
        # workflow definitions and SDK callers. Fresh executions always follow
        # the selected preset head; exact UUID pins are internal run snapshots.
        return await self.get_current_version_for_preset(preset)

    async def load_selected_mcp_integrations(
        self, mcp_integrations: list[str] | None, *, raise_on_missing: bool = True
    ) -> list[MCPIntegration]:
        """Load selected MCP integrations after validating workspace access."""
        if not mcp_integrations:
            return []

        available = await IntegrationService(
            self.session, role=self.role
        ).list_mcp_integrations()
        return self._select_mcp_integrations(
            mcp_integrations, available, raise_on_missing=raise_on_missing
        )

    def _select_mcp_integrations(
        self,
        mcp_integrations: Sequence[str],
        available_mcp_integrations: Sequence[MCPIntegration],
        *,
        raise_on_missing: bool = True,
    ) -> list[MCPIntegration]:
        """Validate authored selections against already-loaded workspace metadata."""
        # Convert string IDs to UUIDs for validation
        mcp_integration_ids = set()
        for mcp_id in mcp_integrations:
            try:
                mcp_integration_ids.add(uuid.UUID(mcp_id))
            except ValueError as err:
                raise TracecatValidationError(
                    f"Invalid MCP integration ID format: {mcp_id}"
                ) from err

        available_mcp_integration_ids = {
            mcp_integration.id for mcp_integration in available_mcp_integrations
        }

        # Check if all requested IDs exist
        if missing_ids := mcp_integration_ids - available_mcp_integration_ids:
            missing_str = sorted(str(mcp_id) for mcp_id in missing_ids)
            if raise_on_missing:
                raise TracecatValidationError(
                    f"{len(missing_ids)} MCP integrations were not found in this workspace: {missing_str}"
                )
            logger.warning(
                "Skipping missing MCP integrations while checking preset transport requirements",
                workspace_id=str(self.workspace_id),
                missing_mcp_integration_ids=missing_str,
            )

        return [
            mcp_integration
            for mcp_integration in available_mcp_integrations
            if mcp_integration.id in mcp_integration_ids
        ]

    async def _resolve_preset_subagent_configs(
        self,
        agents: AgentSubagentsConfig | dict[str, Any] | None,
        *,
        parent_preset_id: uuid.UUID,
        parent_slug: str,
    ) -> dict[str, Any]:
        """Resolve and validate a preset's subagent configuration."""
        config = AgentSubagentsConfig.model_validate({} if agents is None else agents)
        # Persisted refs (e.g. restored historical configs) already carry preset
        # ids; validate them before resolution, which would otherwise surface an
        # soft-deleted child as a generic version-not-found error.
        persisted_refs = [
            ref
            for ref in config.subagents
            if isinstance(ref, ResolvedAttachedSubagentRef)
        ]
        if persisted_refs:
            await self._lock_active_subagent_presets(
                ResolvedAgentsConfig(subagents=persisted_refs)
            )
        resolved = await resolve_agents_config(
            self,
            agents=config,
            parent_preset_id=parent_preset_id,
            parent_slug=parent_slug,
            follow_latest_versions=True,
            supports_subagent_approvals=subagent_approvals_available(),
        )
        binding = resolved.to_agents_binding()
        await self._lock_active_subagent_presets(binding)
        return binding.model_dump(mode="json")

    async def _lock_active_subagent_presets(self, agents: ResolvedAgentsConfig) -> None:
        """Lock active child presets before saving head subagent bindings."""
        preset_ids = {subagent.preset_id for subagent in agents.subagents}
        if not preset_ids:
            return

        stmt = (
            select(AgentPreset.id)
            .where(
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.id.in_(preset_ids),
                AgentPreset.deleted_at.is_(None),
            )
            # Deterministic lock order prevents ABBA deadlocks between
            # concurrent saves whose subagent sets overlap.
            .order_by(AgentPreset.id)
            .with_for_update()
        )
        active_ids = set((await self.session.execute(stmt)).scalars().all())
        if missing_ids := preset_ids - active_ids:
            missing_refs = sorted(
                {
                    subagent.preset
                    for subagent in agents.subagents
                    if subagent.preset_id in missing_ids
                }
            )
            raise TracecatValidationError(
                "Cannot save preset because it references soft-deleted or missing "
                f"subagent presets: {missing_refs}"
            )

    def _sanitize_persisted_stdio_args(
        self,
        *,
        mcp_integration_id: uuid.UUID,
        command: str,
        args: list[str] | None,
    ) -> list[str]:
        """Remove runtime-controlled options from a persisted stdio config."""
        sanitized_args, protected_options = sanitize_mcp_command_args(
            command=command,
            args=args,
        )
        if protected_options:
            logger.warning(
                "Ignoring protected stdio MCP command options from persisted integration",
                workspace_id=str(self.workspace_id),
                mcp_integration_id=str(mcp_integration_id),
                command=command,
                options=sorted(protected_options),
            )
        return sanitized_args

    def _sanitize_persisted_stdio_env(
        self,
        *,
        mcp_integration_id: uuid.UUID,
        env: dict[str, str],
    ) -> dict[str, str]:
        """Remove runtime-controlled variables from a persisted stdio config."""
        protected_env_keys = AGENT_RUNTIME_PROTECTED_ENV_VARS & env.keys()
        if protected_env_keys:
            logger.warning(
                "Ignoring protected stdio MCP environment variables from persisted integration",
                workspace_id=str(self.workspace_id),
                mcp_integration_id=str(mcp_integration_id),
                env_keys=sorted(protected_env_keys),
            )
        return {
            key: value
            for key, value in env.items()
            if key not in AGENT_RUNTIME_PROTECTED_ENV_VARS
        }

    async def resolve_mcp_integrations(
        self, mcp_integrations: list[str] | None
    ) -> list[MCPServerConfig] | None:
        """Resolve MCP integrations into MCP server configs."""
        if not mcp_integrations:
            return None

        integrations_service = IntegrationService(self.session, role=self.role)
        available_mcp_integrations = await integrations_service.list_mcp_integrations()
        by_id = {
            mcp_integration.id: mcp_integration
            for mcp_integration in available_mcp_integrations
        }

        mcp_servers: list[MCPServerConfig] = []

        for mcp_id_str in mcp_integrations:
            try:
                mcp_integration_id = uuid.UUID(mcp_id_str)
            except ValueError:
                logger.warning(
                    "Invalid MCP integration ID format, skipping: %r",
                    mcp_id_str,
                    extra={
                        "workspace_id": str(self.workspace_id),
                        "mcp_id": mcp_id_str,
                    },
                )
                continue

            if mcp_integration_id not in by_id:
                logger.warning(
                    "MCP integration not found, skipping: %r",
                    mcp_integration_id,
                    extra={
                        "workspace_id": str(self.workspace_id),
                        "mcp_integration_id": str(mcp_integration_id),
                    },
                )
                continue

            mcp_integration = by_id[mcp_integration_id]

            # Handle stdio-type servers
            if mcp_integration.server_type == "stdio":
                if not mcp_integration.stdio_command:
                    logger.warning(
                        "Stdio-type MCP integration %r has no stdio_command specified",
                        mcp_integration.name,
                        extra={
                            "workspace_id": str(self.workspace_id),
                            "mcp_integration_id": str(mcp_integration.id),
                        },
                    )
                    continue

                # Decrypt stdio_env if present
                stdio_env = integrations_service.decrypt_stdio_env(mcp_integration)
                if stdio_env:
                    stdio_env = self._sanitize_persisted_stdio_env(
                        mcp_integration_id=mcp_integration.id,
                        env=stdio_env,
                    )
                if stdio_env:
                    try:
                        stdio_env = await self.resolve_stdio_env(
                            stdio_env=stdio_env,
                            mcp_integration_id=mcp_integration.id,
                            mcp_integration_slug=mcp_integration.slug,
                        )
                    except Exception as e:
                        logger.warning(
                            "Stdio env resolution failed for MCP integration %r: %s",
                            mcp_integration.name,
                            str(e),
                            extra={
                                "workspace_id": str(self.workspace_id),
                                "mcp_integration_id": str(mcp_integration.id),
                                "mcp_integration_slug": mcp_integration.slug,
                                "env_keys": sorted(stdio_env.keys()),
                            },
                        )
                        continue

                stdio_args = self._sanitize_persisted_stdio_args(
                    mcp_integration_id=mcp_integration.id,
                    command=mcp_integration.stdio_command,
                    args=mcp_integration.stdio_args,
                )

                # Re-validate command config at resolution time
                try:
                    validate_mcp_command_config(
                        command=mcp_integration.stdio_command,
                        args=stdio_args,
                        env=stdio_env,
                        name=mcp_integration.slug,
                    )
                except MCPValidationError as e:
                    logger.warning(
                        "Stdio-type MCP integration %r failed validation: %s",
                        mcp_integration.name,
                        str(e),
                        extra={
                            "workspace_id": str(self.workspace_id),
                            "mcp_integration_id": str(mcp_integration.id),
                        },
                    )
                    continue

                command_config: MCPServerConfig = {
                    "type": "stdio",
                    "name": mcp_integration.slug,
                    "command": mcp_integration.stdio_command,
                    "id": str(mcp_integration.id),
                }
                if stdio_args:
                    command_config["args"] = stdio_args
                if stdio_env:
                    command_config["env"] = stdio_env
                if mcp_integration.timeout:
                    command_config["timeout"] = mcp_integration.timeout

                mcp_servers.append(command_config)
                continue

            # Handle HTTP-type servers (default)
            try:
                http_config = await integrations_service.resolve_mcp_http_server_config(
                    mcp_integration
                )
            except MCPConfigurationError as e:
                logger.warning(
                    "Failed to resolve HTTP MCP integration %r, skipping: %s",
                    mcp_integration.name,
                    str(e),
                    extra={
                        "workspace_id": str(self.workspace_id),
                        "mcp_integration_id": str(mcp_integration.id),
                    },
                )
                continue
            mcp_servers.append(http_config)

        if not mcp_servers:
            raise TracecatValidationError(
                "No matching MCP integrations found for this preset in the workspace"
            )

        return mcp_servers

    async def resolve_mcp_integration_refs(
        self, mcp_integrations: list[str] | None
    ) -> list[MCPServerConfig] | None:
        """Resolve MCP integration IDs into ``MCPServerConfig``s without secrets.

        Returns metadata only — ``headers`` and stdio ``env`` are intentionally
        omitted. Each config carries its source ``id`` so trusted callers can
        re-resolve secrets per use via :meth:`resolve_mcp_integration_secrets`.

        Safe to serialize across Temporal boundaries.

        Returns ``None`` when ``mcp_integrations`` is empty. Raises
        ``TracecatValidationError`` when at least one integration was
        requested but none could be resolved — mirrors the behavior of
        :meth:`resolve_mcp_integrations`.
        """
        if not mcp_integrations:
            return None

        integrations_service = IntegrationService(self.session, role=self.role)
        available = await integrations_service.list_mcp_integrations()
        by_id = {integration.id: integration for integration in available}
        return self.mcp_integration_refs(mcp_integrations, by_id)

    def mcp_integration_refs(
        self,
        mcp_integrations: Sequence[str],
        by_id: Mapping[uuid.UUID, MCPIntegration],
    ) -> list[MCPServerConfig]:
        """Materialize secret-free transport references from loaded integrations."""
        refs: list[MCPServerConfig] = []
        for mcp_id_str in mcp_integrations:
            try:
                mcp_integration_id = uuid.UUID(mcp_id_str)
            except ValueError:
                logger.warning(
                    "Invalid MCP integration ID format, skipping: %r",
                    mcp_id_str,
                    extra={
                        "workspace_id": str(self.workspace_id),
                        "mcp_id": mcp_id_str,
                    },
                )
                continue

            mcp_integration = by_id.get(mcp_integration_id)
            if mcp_integration is None or not self._in_workspace(mcp_integration):
                logger.warning(
                    "MCP integration not found, skipping: %r",
                    mcp_integration_id,
                    extra={
                        "workspace_id": str(self.workspace_id),
                        "mcp_integration_id": str(mcp_integration_id),
                    },
                )
                continue

            if mcp_integration.server_type == "stdio":
                if not mcp_integration.stdio_command:
                    logger.warning(
                        "Stdio MCP integration %r has no stdio_command, skipping",
                        mcp_integration.name,
                        extra={
                            "workspace_id": str(self.workspace_id),
                            "mcp_integration_id": str(mcp_integration.id),
                        },
                    )
                    continue
                stdio_args = self._sanitize_persisted_stdio_args(
                    mcp_integration_id=mcp_integration.id,
                    command=mcp_integration.stdio_command,
                    args=mcp_integration.stdio_args,
                )

                # Re-validate command policy at resolution time. Protected options
                # in legacy rows are removed above; other violations are rejected.
                try:
                    validate_mcp_command_config(
                        command=mcp_integration.stdio_command,
                        args=stdio_args,
                        env=None,
                        name=mcp_integration.slug,
                    )
                except MCPValidationError as e:
                    logger.warning(
                        "Stdio MCP integration %r failed command validation, skipping: %s",
                        mcp_integration.name,
                        str(e),
                        extra={
                            "workspace_id": str(self.workspace_id),
                            "mcp_integration_id": str(mcp_integration.id),
                        },
                    )
                    continue
                stdio_ref: MCPStdioServerConfig = {
                    "type": "stdio",
                    "name": mcp_integration.slug,
                    "command": mcp_integration.stdio_command,
                    "id": str(mcp_integration.id),
                }
                if stdio_args:
                    stdio_ref["args"] = stdio_args
                if mcp_integration.timeout is not None:
                    stdio_ref["timeout"] = mcp_integration.timeout
                stored_tools = MCPToolSummary.validate_stored(
                    mcp_integration.tools,
                    mcp_integration_id=mcp_integration.id,
                )
                if stored_tools is not None:
                    active_tools = cast(
                        list[MCPServerToolSummary],
                        [
                            tool.model_dump(exclude_none=True, exclude={"input_schema"})
                            for tool in stored_tools
                            if tool.enabled and tool.status == "available"
                        ],
                    )
                    stdio_ref["tools"] = active_tools
                refs.append(stdio_ref)
                continue

            if not mcp_integration.server_uri:
                logger.warning(
                    "HTTP MCP integration %r has no server_uri, skipping",
                    mcp_integration.name,
                    extra={
                        "workspace_id": str(self.workspace_id),
                        "mcp_integration_id": str(mcp_integration.id),
                    },
                )
                continue
            if is_tracecat_registry_server_name(mcp_integration.slug):
                raise TracecatValidationError(
                    "MCP integration slug conflicts with the built-in registry. "
                    "Recreate the integration to assign a safe slug.",
                    detail={
                        "code": "reserved_mcp_integration_slug",
                        "mcp_integration_id": str(mcp_integration.id),
                    },
                )
            http_ref: MCPHttpServerConfig = {
                "type": "http",
                # Display names need not be unique; route by the workspace-unique slug.
                "name": mcp_integration.slug,
                "url": mcp_integration.server_uri,
                "id": str(mcp_integration.id),
            }
            if mcp_integration.timeout is not None:
                http_ref["timeout"] = mcp_integration.timeout
            if mcp_integration.tunnel_id is not None:
                http_ref["tunnel_id"] = str(mcp_integration.tunnel_id)
            refs.append(http_ref)

        if not refs:
            raise TracecatValidationError(
                "No matching MCP integrations found in the workspace"
            )

        return refs

    async def load_mcp_integrations(
        self, mcp_integration_ids: Collection[uuid.UUID]
    ) -> dict[uuid.UUID, MCPIntegration]:
        """Load the requested MCP integrations in this workspace in one read.

        Pass the rows to :meth:`mcp_integration_refs`,
        :meth:`mcp_tool_policies` and
        :meth:`resolve_loaded_mcp_integration_secrets` instead of re-reading
        them per use. IDs outside the workspace are absent from the result.
        """
        if not mcp_integration_ids:
            return {}
        integrations = await IntegrationService(
            self.session, role=self.role
        ).get_mcp_integrations(mcp_integration_ids)
        return {integration.id: integration for integration in integrations}

    def _in_workspace(self, mcp_integration: MCPIntegration) -> bool:
        """Whether a caller-supplied row belongs to this service's workspace.

        Methods that take loaded rows re-check ownership so a row fetched
        without the workspace predicate can never leak another workspace's
        policy or credentials.
        """
        return mcp_integration.workspace_id == self.workspace_id

    def mcp_tool_policies(
        self, integrations: Collection[MCPIntegration]
    ) -> dict[uuid.UUID, dict[str, MCPToolSummary]]:
        """Index stored tool policy without loading integration metadata again.

        Rows from other workspaces are ignored.
        """
        policies: dict[uuid.UUID, dict[str, MCPToolSummary]] = {}
        for mcp_integration in integrations:
            if not self._in_workspace(mcp_integration):
                continue
            tools = MCPToolSummary.validate_stored(
                mcp_integration.tools,
                mcp_integration_id=mcp_integration.id,
            )
            if tools is None:
                continue
            policies[mcp_integration.id] = {tool.name: tool for tool in tools}

        return policies

    def _resolve_tool_mcp_grants(
        self,
        grants: Sequence[SkillMcpGrant],
        integrations: Mapping[uuid.UUID, MCPIntegration],
    ) -> list[MCPServerConfig] | None:
        """Materialize the combined MCP selection without secrets."""
        if not grants:
            return None
        merged: list[MCPServerConfig] = []
        resolved = self.mcp_integration_refs(
            [str(grant.mcp_integration_id) for grant in grants], integrations
        )
        resolved_by_id = {
            uuid.UUID(config_id): config
            for config in resolved or ()
            if (config_id := config.get("id")) is not None
        }
        policies_by_id = self.mcp_tool_policies(
            [
                integrations[grant.mcp_integration_id]
                for grant in grants
                if grant.mcp_integration_id in integrations
            ]
        )
        for grant in grants:
            config = resolved_by_id.get(grant.mcp_integration_id)
            if config is None:
                raise TracecatValidationError(
                    "Selected MCP integration could not be resolved",
                    detail={
                        "code": "skill_mcp_integrations_unavailable",
                        "mcp_integration_id": str(grant.mcp_integration_id),
                    },
                )
            projected_config = cast(MCPServerConfig, {**config})
            if grant.tool_names is not None:
                policies = policies_by_id.get(grant.mcp_integration_id, {})
                projected_config["tools"] = cast(
                    list[MCPServerToolSummary],
                    [
                        policy.model_dump(exclude_none=True, exclude={"input_schema"})
                        for tool_name in sorted(grant.tool_names)
                        if (policy := policies.get(tool_name)) is not None
                    ],
                )
            merged.append(projected_config)
        return merged

    async def resolve_mcp_integration_secrets(
        self, mcp_integration_id: uuid.UUID
    ) -> dict[str, str] | None:
        """Resolve the secret material for a single MCP integration.

        Returns the headers/env dict (depending on server type) freshly
        decrypted, with OAuth tokens refreshed if applicable. Returns
        ``None`` only when the integration is not found or has no secrets to
        resolve.

        Call this at the trusted edge per use — never propagate the result
        across a Temporal boundary.

        Raises:
            MCPSecretResolutionError: If configured credentials/env exist but
                cannot be resolved.
        """
        mcp_integration = await IntegrationService(
            self.session, role=self.role
        ).get_mcp_integration(mcp_integration_id=mcp_integration_id)
        if mcp_integration is None:
            logger.warning(
                "MCP integration not found",
                extra={
                    "workspace_id": str(self.workspace_id),
                    "mcp_integration_id": str(mcp_integration_id),
                },
            )
            return None
        return await self.resolve_loaded_mcp_integration_secrets(mcp_integration)

    async def resolve_loaded_mcp_integration_secrets(
        self, mcp_integration: MCPIntegration
    ) -> dict[str, str] | None:
        """Resolve secrets for a row loaded from this workspace.

        Same contract as :meth:`resolve_mcp_integration_secrets`, minus the
        lookup. A row from another workspace is treated as not found.
        """
        if not self._in_workspace(mcp_integration):
            logger.warning(
                "MCP integration not found",
                extra={
                    "workspace_id": str(self.workspace_id),
                    "mcp_integration_id": str(mcp_integration.id),
                },
            )
            return None
        integrations_service = IntegrationService(self.session, role=self.role)
        if mcp_integration.server_type == "stdio":
            stdio_env = integrations_service.decrypt_stdio_env(mcp_integration)
            if not stdio_env:
                return None
            try:
                return await self.resolve_stdio_env(
                    stdio_env=stdio_env,
                    mcp_integration_id=mcp_integration.id,
                    mcp_integration_slug=mcp_integration.slug,
                )
            except Exception as e:
                logger.warning(
                    "Stdio env resolution failed for MCP integration %r: %s",
                    mcp_integration.name,
                    str(e),
                    extra={
                        "workspace_id": str(self.workspace_id),
                        "mcp_integration_id": str(mcp_integration.id),
                    },
                )
                raise MCPSecretResolutionError(
                    "Stdio MCP integration env could not be resolved",
                    mcp_integration_id=mcp_integration.id,
                    server_name=mcp_integration.name,
                    server_slug=mcp_integration.slug,
                ) from e

        # HTTP server — resolve headers per auth type.
        try:
            server_config = await integrations_service.resolve_mcp_http_server_config(
                mcp_integration
            )
        except MCPConfigurationError as e:
            logger.warning(
                "Failed to resolve secrets for HTTP MCP integration %r: %s",
                mcp_integration.name,
                str(e),
                extra={
                    "workspace_id": str(self.workspace_id),
                    "mcp_integration_id": str(mcp_integration.id),
                },
            )
            if mcp_integration.auth_type in {MCPAuthType.OAUTH2, MCPAuthType.CUSTOM}:
                raise MCPSecretResolutionError(
                    "HTTP MCP integration credentials could not be resolved",
                    mcp_integration_id=mcp_integration.id,
                    server_name=mcp_integration.name,
                    server_slug=mcp_integration.slug,
                ) from e
            return None
        return server_config.get("headers", {})

    async def resolve_stdio_mcp_integration(
        self, integration: MCPIntegration, *, resolve_env: bool
    ) -> StdioMCPIntegrationSnapshot | None:
        """Derive a stdio integration's config, policy and env from one row.

        Everything comes from the single workspace-scoped row the caller
        loaded, so a concurrent edit can't pair the old command with the new
        env. Returns ``None`` when the row isn't a stdio server or belongs to
        another workspace.

        Raises:
            TracecatValidationError: If the saved command fails validation.
            MCPSecretResolutionError: If ``resolve_env`` is set and the env
                cannot be resolved.
        """
        if integration.server_type != "stdio" or not self._in_workspace(integration):
            return None
        integrations_service = IntegrationService(self.session, role=self.role)
        refs = self.mcp_integration_refs(
            [str(integration.id)], {integration.id: integration}
        )
        config = refs[0]
        if not is_stdio_mcp_server(config):
            return None
        env: dict[str, str] | None = None
        stored_env = (
            integrations_service.decrypt_stdio_env(integration) if resolve_env else None
        )
        # Same order as resolve_mcp_integrations: drop runtime-controlled keys
        # from legacy rows, resolve templates, then validate the resolved env.
        if stored_env and (
            stdio_env := self._sanitize_persisted_stdio_env(
                mcp_integration_id=integration.id, env=stored_env
            )
        ):
            try:
                env = await self.resolve_stdio_env(
                    stdio_env=stdio_env,
                    mcp_integration_id=integration.id,
                    mcp_integration_slug=integration.slug,
                )
            except Exception as e:
                raise MCPSecretResolutionError(
                    "Stdio MCP integration env could not be resolved",
                    mcp_integration_id=integration.id,
                    server_name=integration.name,
                    server_slug=integration.slug,
                ) from e
            env_valid = True
            try:
                validate_mcp_command_config(
                    command=config["command"],
                    args=config.get("args"),
                    env=env,
                    name=integration.slug,
                )
            except MCPValidationError:
                env_valid = False
            # Raise outside the handler: the validation error can quote
            # resolved values and must not ride along as __context__.
            if not env_valid:
                raise TracecatValidationError(
                    "Stdio MCP integration env failed validation"
                )
        return StdioMCPIntegrationSnapshot(
            config=config,
            tools=self.mcp_tool_policies([integration]).get(integration.id, {}),
            env=env,
        )

    async def resolve_stdio_env(
        self,
        *,
        stdio_env: dict[str, str],
        mcp_integration_id: uuid.UUID,
        mcp_integration_slug: str,
    ) -> dict[str, str]:
        """Resolve template expressions in stdio_env using workspace secrets/vars."""
        collected = collect_expressions(stdio_env)
        if not collected.secrets and not collected.variables:
            return stdio_env

        secrets = await secrets_manager.get_action_secrets(
            secret_exprs=collected.secrets,
            action_secrets=set(),
        )
        vars_map = await get_workspace_variables(
            variable_exprs=collected.variables,
            role=self.role,
        )

        context = create_default_execution_context()
        context["SECRETS"] = secrets
        context["VARS"] = vars_map

        # Expression errors echo their operand and can carry secret plaintext:
        # failures surface as a chainless masked copy.
        resolved = call_with_masked_errors(
            lambda: eval_templated_object(stdio_env, operand=context),
            masks=collect_mask_values([secrets]),
        )
        if not isinstance(resolved, dict):
            raise TracecatValidationError(
                "Resolved stdio_env must be a JSON object with string values"
            )

        # Keys are resolved too and may be secret plaintext: locate by position.
        non_string_entries = [
            position
            for position, value in enumerate(resolved.values(), start=1)
            if not isinstance(value, str)
        ]
        if non_string_entries:
            raise TracecatValidationError(
                "Resolved stdio_env values must be strings "
                f"(invalid entries: {non_string_entries})"
            )

        logger.info(
            "Resolved stdio_env template expressions",
            workspace_id=str(self.workspace_id),
            mcp_integration_id=str(mcp_integration_id),
            mcp_integration_slug=mcp_integration_slug,
            env_key_count=len(resolved),
            secret_ref_count=len(collected.secrets),
            var_ref_count=len(collected.variables),
        )

        return cast(dict[str, str], resolved)

    async def _normalize_and_validate_slug(
        self,
        *,
        proposed_slug: str | None,
        fallback_name: str,
        exclude_id: uuid.UUID | None = None,
    ) -> str:
        base = proposed_slug or fallback_name
        slug = slugify(base, separator="-")
        if not slug:
            raise TracecatValidationError("Agent preset slug cannot be empty")
        if (
            content_pack_enabled()
            and not bypass_active()
            and slug.startswith(BUILTIN_SLUG_PREFIX)
        ):
            allow_unchanged = False
            if exclude_id is not None:
                existing_slug = await self.session.scalar(
                    select(AgentPreset.slug).where(
                        AgentPreset.workspace_id == self.workspace_id,
                        AgentPreset.id == exclude_id,
                    )
                )
                allow_unchanged = existing_slug == slug
            if not allow_unchanged:
                source_hint = (
                    f" (derived from name '{fallback_name}')"
                    if not proposed_slug
                    else ""
                )
                raise TracecatValidationError(
                    f"Agent preset slug '{slug}'{source_hint} uses the reserved "
                    f"'{BUILTIN_SLUG_PREFIX}' prefix for built-in resources. "
                    "Choose a different slug or name.",
                    detail={
                        "code": "reserved_builtin_prefix",
                        "prefix": BUILTIN_SLUG_PREFIX,
                    },
                )

        stmt = select(AgentPreset).where(
            AgentPreset.workspace_id == self.workspace_id,
            AgentPreset.slug == slug,
            AgentPreset.deleted_at.is_(None),
        )
        if exclude_id is not None:
            stmt = stmt.where(AgentPreset.id != exclude_id)

        result = await self.session.execute(stmt)
        if result.scalars().first() is not None:
            raise TracecatValidationError(
                f"Agent preset slug '{slug}' is already in use for this workspace",
            )
        return slug

    async def get_preset(
        self, preset_id: uuid.UUID, *, include_deleted: bool = False
    ) -> AgentPreset | None:
        """Get an agent preset by ID with proper error handling."""
        predicates = [
            AgentPreset.workspace_id == self.workspace_id,
            AgentPreset.id == preset_id,
        ]
        if not include_deleted:
            predicates.append(AgentPreset.deleted_at.is_(None))
        stmt = select(AgentPreset).where(*predicates)
        if include_deleted:
            stmt = with_deleted(stmt)
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def get_preset_by_slug(
        self, slug: str, *, include_deleted: bool = False
    ) -> AgentPreset | None:
        """Get an agent preset by slug with proper error handling."""
        predicates = [
            AgentPreset.workspace_id == self.workspace_id,
            AgentPreset.slug == slug,
        ]
        if not include_deleted:
            predicates.append(AgentPreset.deleted_at.is_(None))
        stmt = select(AgentPreset).where(*predicates)
        if include_deleted:
            stmt = with_deleted(stmt)
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def list_versions(
        self,
        preset_id: uuid.UUID,
        params: CursorPaginationParams,
    ) -> CursorPaginatedResponse[AgentPresetVersionReadMinimal]:
        """List immutable preset version metadata ordered newest first."""
        paginator = BaseCursorPaginator(self.session)
        # Load only the columns the minimal read and tool policy need; skip
        # ``instructions`` and other large execution fields for list rows.
        stmt = (
            select(AgentPresetVersion)
            .options(
                load_only(
                    AgentPresetVersion.id,
                    AgentPresetVersion.preset_id,
                    AgentPresetVersion.workspace_id,
                    AgentPresetVersion.version,
                    AgentPresetVersion.actions,
                    AgentPresetVersion.namespaces,
                    AgentPresetVersion.mcp_integrations,
                    AgentPresetVersion.tool_approvals,
                    AgentPresetVersion.agents,
                    AgentPresetVersion.enable_internet_access,
                    AgentPresetVersion.created_at,
                    AgentPresetVersion.updated_at,
                )
            )
            .where(
                AgentPresetVersion.workspace_id == self.workspace_id,
                AgentPresetVersion.preset_id == preset_id,
            )
        )
        if params.cursor:
            try:
                cursor_data = paginator.decode_cursor(params.cursor)
                cursor_id = uuid.UUID(cursor_data.id)
            except ValueError as err:
                raise TracecatValidationError(
                    "Invalid cursor for agent preset versions"
                ) from err
            cursor_version = cursor_data.sort_value
            if not isinstance(cursor_version, int):
                raise TracecatValidationError(
                    "Invalid cursor for agent preset versions"
                )
            cursor_predicate = sa.or_(
                AgentPresetVersion.version > cursor_version,
                sa.and_(
                    AgentPresetVersion.version == cursor_version,
                    AgentPresetVersion.id > cursor_id,
                ),
            )
            if not params.reverse:
                cursor_predicate = sa.or_(
                    AgentPresetVersion.version < cursor_version,
                    sa.and_(
                        AgentPresetVersion.version == cursor_version,
                        AgentPresetVersion.id < cursor_id,
                    ),
                )
            stmt = stmt.where(cursor_predicate)

        if params.reverse:
            stmt = stmt.order_by(
                AgentPresetVersion.version.asc(),
                AgentPresetVersion.id.asc(),
            )
        else:
            stmt = stmt.order_by(
                AgentPresetVersion.version.desc(),
                AgentPresetVersion.id.desc(),
            )
        stmt = stmt.limit(params.limit + 1)
        result = await self.session.execute(stmt)
        rows = result.scalars().all()
        policies = await self.resolve_tool_policies(
            rows, use_latest_skill_versions=False
        )
        supports_subagent_approvals = subagent_approvals_available()
        versions = [
            AgentPresetVersionReadMinimal(
                id=row.id,
                preset_id=row.preset_id,
                workspace_id=row.workspace_id,
                version=row.version,
                created_at=row.created_at,
                updated_at=row.updated_at,
                capabilities=_agent_preset_capabilities(
                    agents_config=row.agents,
                    tool_approvals=policies[row.id].tool_approvals,
                    enable_internet_access=row.enable_internet_access
                    or policies[row.id].requires_internet_access,
                ),
                subagent_eligibility=build_subagent_eligibility(
                    agents_config=row.agents,
                    tool_approvals=policies[row.id].tool_approvals,
                    supports_subagent_approvals=supports_subagent_approvals,
                ),
            )
            for row in rows
        ]
        has_more = len(versions) > params.limit
        items = versions[: params.limit]

        next_cursor = None
        if has_more and items:
            last_version = items[-1]
            next_cursor = paginator.encode_cursor(
                last_version.id,
                sort_column="version",
                sort_value=last_version.version,
            )

        prev_cursor = None
        if params.cursor and items:
            first_version = items[0]
            prev_cursor = paginator.encode_cursor(
                first_version.id,
                sort_column="version",
                sort_value=first_version.version,
            )

        return CursorPaginatedResponse(
            items=list(items),
            next_cursor=next_cursor,
            prev_cursor=prev_cursor,
            has_more=has_more,
            has_previous=params.cursor is not None,
        )

    async def get_version(self, version_id: uuid.UUID) -> AgentPresetVersion | None:
        """Get a preset version by ID."""
        stmt = select(AgentPresetVersion).where(
            AgentPresetVersion.workspace_id == self.workspace_id,
            AgentPresetVersion.id == version_id,
        )
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def get_active_version(
        self,
        *,
        version_id: uuid.UUID,
        preset_id: uuid.UUID | None = None,
    ) -> AgentPresetVersion | None:
        """Get a preset version only when its parent preset is active.

        ``preset_id`` additionally scopes the version to that preset.
        """
        stmt = (
            select(AgentPresetVersion)
            .join(AgentPreset, AgentPresetVersion.preset_id == AgentPreset.id)
            .where(
                AgentPresetVersion.workspace_id == self.workspace_id,
                AgentPresetVersion.id == version_id,
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.deleted_at.is_(None),
            )
        )
        if preset_id is not None:
            stmt = stmt.where(AgentPresetVersion.preset_id == preset_id)
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def get_version_by_number(
        self, *, preset_id: uuid.UUID, version: int
    ) -> AgentPresetVersion | None:
        """Get a preset version by logical preset and version number."""
        stmt = select(AgentPresetVersion).where(
            AgentPresetVersion.workspace_id == self.workspace_id,
            AgentPresetVersion.preset_id == preset_id,
            AgentPresetVersion.version == version,
        )
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def _binding_specs_from_inputs(
        self,
        bindings: Sequence[AgentPresetSkillBindingBase],
        *,
        for_update: bool = False,
    ) -> list[SkillBindingSpec]:
        """Normalize authored Skill head bindings to current versions."""

        return await self._current_skill_binding_specs(
            [binding.skill_id for binding in bindings],
            for_update=for_update,
        )

    async def _get_head_skill_binding_specs(
        self, preset_id: uuid.UUID
    ) -> list[SkillBindingSpec]:
        """Return the current head bindings for a preset."""

        stmt = select(
            AgentPresetSkill.skill_id,
            AgentPresetSkill.skill_version_id,
        ).where(
            AgentPresetSkill.workspace_id == self.workspace_id,
            AgentPresetSkill.preset_id == preset_id,
        )
        rows = (await self.session.execute(stmt)).tuples().all()
        return sorted(
            SkillBindingSpec(skill_id, skill_version_id)
            for skill_id, skill_version_id in rows
        )

    async def _current_skill_binding_specs(
        self,
        skill_ids: Sequence[uuid.UUID],
        *,
        for_update: bool = False,
        include_deleted: bool = False,
    ) -> list[SkillBindingSpec]:
        """Return bindable Skill head IDs with their current versions.

        Args:
            skill_ids: Skill head IDs to resolve.
            for_update: Lock the Skill rows in ID order.
            include_deleted: Resolve every skill, archived or not.
        """

        if not skill_ids:
            return []
        validate_no_duplicate_skill_ids(skill_ids)

        normalized_ids = sorted(set(skill_ids), key=str)
        predicates = [
            Skill.workspace_id == self.workspace_id,
            Skill.id.in_(normalized_ids),
        ]
        if not include_deleted:
            is_live = sa.and_(Skill.deleted_at.is_(None), Skill.archived_at.is_(None))
            predicates.append(is_live)
        stmt = select(Skill).where(*predicates)
        if include_deleted:
            stmt = with_deleted(stmt)
        if for_update:
            stmt = stmt.order_by(Skill.id).with_for_update()
        skills = {
            skill.id: skill
            for skill in (await self.session.execute(stmt)).scalars().all()
        }
        missing = [str(skill_id) for skill_id in skill_ids if skill_id not in skills]
        if missing:
            raise TracecatValidationError(
                f"Some skills were not found in this workspace: {sorted(missing)}",
                detail={"code": "skill_not_found", "missing_skill_ids": missing},
            )

        specs: list[SkillBindingSpec] = []
        for skill_id in skill_ids:
            skill = skills[skill_id]
            if skill.current_version_id is None:
                raise TracecatValidationError(
                    f"Skill '{skill.name}' has no published version",
                    detail={"code": "skill_not_published", "skill_id": str(skill.id)},
                )
            specs.append(SkillBindingSpec(skill_id, skill.current_version_id))
        return sorted(specs)

    async def _resolve_head_skill_binding_specs(
        self, preset_id: uuid.UUID, *, for_update: bool = False
    ) -> list[SkillBindingSpec]:
        """Resolve a preset's Skill head edges to current immutable versions."""

        stmt = select(AgentPresetSkill.skill_id).where(
            AgentPresetSkill.workspace_id == self.workspace_id,
            AgentPresetSkill.preset_id == preset_id,
        )
        skill_ids = (await self.session.execute(stmt)).scalars().all()
        return await self._current_skill_binding_specs(
            list(skill_ids),
            for_update=for_update,
        )

    async def _validate_unique_skill_binding_names(
        self,
        binding_specs: Sequence[SkillBindingSpec],
        *,
        preset_id: uuid.UUID,
    ) -> None:
        """Reject duplicate names in one exact resolved Skill binding set."""

        if not binding_specs:
            return
        duplicate_name_stmt = (
            select(
                SkillVersion.name,
                func.count(SkillVersion.id).label("binding_count"),
            )
            .where(
                SkillVersion.workspace_id == self.workspace_id,
                SkillVersion.id.in_(
                    [binding.skill_version_id for binding in binding_specs]
                ),
            )
            .group_by(SkillVersion.name)
            .having(func.count(SkillVersion.id) > 1)
        )
        duplicate_names = sorted(
            name
            for name, _count in (await self.session.execute(duplicate_name_stmt))
            .tuples()
            .all()
            if name is not None
        )
        if duplicate_names:
            raise TracecatValidationError(
                "Agent preset version cannot include duplicate skill names",
                detail={
                    "code": "duplicate_skill_names",
                    "skill_names": duplicate_names,
                    "preset_id": str(preset_id),
                },
            )

    async def _replace_head_skill_bindings(
        self,
        preset_id: uuid.UUID,
        bindings: Sequence[AgentPresetSkillBindingBase] = (),
        *,
        binding_specs: Sequence[SkillBindingSpec] | None = None,
    ) -> None:
        """Replace the mutable head skill bindings for a preset."""

        specs = (
            list(binding_specs)
            if binding_specs is not None
            else await self._binding_specs_from_inputs(bindings, for_update=True)
        )
        await self.session.execute(
            sa.delete(AgentPresetSkill).where(
                AgentPresetSkill.workspace_id == self.workspace_id,
                AgentPresetSkill.preset_id == preset_id,
            )
        )
        for binding in specs:
            self.session.add(
                AgentPresetSkill(
                    workspace_id=self.workspace_id,
                    preset_id=preset_id,
                    skill_id=binding.skill_id,
                    skill_version_id=binding.skill_version_id,
                )
            )
        await self.session.flush()

    async def _snapshot_version_skill_bindings(
        self,
        preset_id: uuid.UUID,
        preset_version_id: uuid.UUID,
        *,
        binding_specs: Sequence[SkillBindingSpec] | None = None,
    ) -> None:
        """Write current Skill versions into an immutable preset snapshot."""

        specs = (
            list(binding_specs)
            if binding_specs is not None
            else await self._resolve_head_skill_binding_specs(
                preset_id,
                for_update=True,
            )
        )
        for binding in specs:
            await self.session.execute(
                sa.update(AgentPresetSkill)
                .where(
                    AgentPresetSkill.workspace_id == self.workspace_id,
                    AgentPresetSkill.preset_id == preset_id,
                    AgentPresetSkill.skill_id == binding.skill_id,
                )
                .values(skill_version_id=binding.skill_version_id)
            )
            self.session.add(
                AgentPresetVersionSkill(
                    workspace_id=self.workspace_id,
                    preset_version_id=preset_version_id,
                    skill_id=binding.skill_id,
                    skill_version_id=binding.skill_version_id,
                )
            )
        await self.session.flush()

    async def _current_skill_bindings_for_version(
        self,
        version_id: uuid.UUID,
        *,
        for_update: bool,
    ) -> list[SkillBindingSpec]:
        """Resolve historical membership against each skill's current head."""
        stmt = select(AgentPresetVersionSkill.skill_id).where(
            AgentPresetVersionSkill.workspace_id == self.workspace_id,
            AgentPresetVersionSkill.preset_version_id == version_id,
        )
        skill_ids = list((await self.session.execute(stmt)).scalars().all())
        return await self._current_skill_binding_specs(
            skill_ids,
            for_update=for_update,
            include_deleted=not for_update,
        )

    async def _compare_version_skill_bindings(
        self, base_version_id: uuid.UUID, compare_version_id: uuid.UUID
    ) -> list[AgentPresetSkillBindingChange]:
        """Return a diff of exact skill version refs between preset versions."""

        base_bindings = {
            binding.skill_id: binding
            for binding in await self._list_version_skill_bindings(base_version_id)
        }
        compare_bindings = {
            binding.skill_id: binding
            for binding in await self._list_version_skill_bindings(compare_version_id)
        }
        skill_changes: list[AgentPresetSkillBindingChange] = []
        for skill_id in sorted(set(base_bindings) | set(compare_bindings)):
            base_binding = base_bindings.get(skill_id)
            compare_binding = compare_bindings.get(skill_id)
            if (
                base_binding is not None
                and compare_binding is not None
                and base_binding.skill_version_id == compare_binding.skill_version_id
            ):
                continue
            skill_name = (
                base_binding.skill_name
                if base_binding is not None
                else compare_binding.skill_name
                if compare_binding is not None
                else str(skill_id)
            )
            skill_changes.append(
                AgentPresetSkillBindingChange(
                    skill_id=skill_id,
                    skill_name=skill_name,
                    old_skill_version_id=(
                        base_binding.skill_version_id if base_binding else None
                    ),
                    old_skill_version=base_binding.skill_version
                    if base_binding
                    else None,
                    new_skill_version_id=(
                        compare_binding.skill_version_id if compare_binding else None
                    ),
                    new_skill_version=(
                        compare_binding.skill_version if compare_binding else None
                    ),
                )
            )
        return skill_changes

    async def _lock_preset_row(self, preset_id: uuid.UUID) -> None:
        """Serialize preset mutations using a row-level lock."""
        stmt = (
            select(AgentPreset.id)
            .where(
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.id == preset_id,
                AgentPreset.deleted_at.is_(None),
            )
            .with_for_update()
        )
        if (await self.session.execute(stmt)).scalar_one_or_none() is None:
            raise TracecatNotFoundError(f"Agent preset '{preset_id}' not found")

    async def _lock_preset_update_dependencies(
        self,
        preset_id: uuid.UUID,
        agents: AgentSubagentsConfig | dict[str, Any] | None,
    ) -> None:
        """Lock a parent and its requested children in deterministic UUID order."""

        config = AgentSubagentsConfig.model_validate({} if agents is None else agents)
        child_ids = {
            ref.preset_id
            for ref in config.subagents
            if isinstance(ref, ResolvedAttachedSubagentRef)
        }
        child_slugs = {
            ref.preset
            for ref in config.subagents
            if not isinstance(ref, ResolvedAttachedSubagentRef)
        }
        identifiers = [AgentPreset.id.in_({preset_id, *child_ids})]
        if child_slugs:
            identifiers.append(AgentPreset.slug.in_(child_slugs))
        stmt = (
            select(AgentPreset.id)
            .where(
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.deleted_at.is_(None),
                sa.or_(*identifiers),
            )
            .order_by(AgentPreset.id)
            .with_for_update()
        )
        locked_ids = set((await self.session.execute(stmt)).scalars().all())
        if preset_id not in locked_ids:
            raise TracecatNotFoundError(f"Agent preset '{preset_id}' not found")

    async def get_current_version_for_preset(
        self, preset: AgentPreset
    ) -> AgentPresetVersion:
        """Return the current version for a preset."""
        if (
            preset.current_version_id is not None
            and (version := await self.get_version(preset.current_version_id))
            is not None
        ):
            return version

        stmt = (
            select(AgentPresetVersion)
            .where(
                AgentPresetVersion.workspace_id == self.workspace_id,
                AgentPresetVersion.preset_id == preset.id,
            )
            .order_by(
                AgentPresetVersion.version.desc(),
                AgentPresetVersion.created_at.desc(),
            )
            .limit(1)
        )
        result = await self.session.execute(stmt)
        if version := result.scalars().first():
            return version
        raise TracecatNotFoundError(
            f"Agent preset version for preset '{preset.id}' not found"
        )

    @require_scope("agent:update")
    @audit_log(resource_type="agent_preset", action="update")
    async def restore_version(
        self, preset: AgentPreset, version: AgentPresetVersion
    ) -> AgentPreset:
        """Restore a historical version as the current preset head."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.AGENT_PRESET,
            local_id=preset.id,
        )
        if version.preset_id != preset.id:
            raise TracecatValidationError(
                "Preset version does not belong to the selected preset"
            )

        # A deletion may have removed dependencies since this snapshot was
        # loaded by the caller. Restore the stored membership, never that cache.
        await self.session.refresh(version)

        restored_bindings = await self._current_skill_bindings_for_version(
            version.id,
            for_update=True,
        )
        await self._lock_preset_update_dependencies(preset.id, version.agents)
        restored_agents = await self._resolve_restored_agents_config(preset, version)
        restored_resources = await self.resources.for_version(version.id)
        await self.resources.validate(
            restored_resources,
            current=await self.resources.for_version(preset.current_version_id),
        )
        self._sync_preset_head_from_version(
            preset,
            version,
            agents=restored_agents,
        )
        await self._replace_head_skill_bindings(
            preset.id,
            binding_specs=restored_bindings,
        )
        await self.publish_preset_head(
            preset,
            preset_locked=True,
            resource_bindings=restored_resources,
        )
        await self.session.commit()
        await self.session.refresh(preset)
        return preset

    async def _resolve_restored_agents_config(
        self,
        preset: AgentPreset,
        version: AgentPresetVersion,
    ) -> dict[str, Any]:
        """Resolve historical agents config before making it active again."""
        agents = await self._resolve_preset_subagent_configs(
            version.agents,
            parent_preset_id=preset.id,
            parent_slug=preset.slug,
        )
        return agents

    async def compare_versions(
        self,
        base_version: AgentPresetVersion,
        compare_version: AgentPresetVersion,
    ) -> AgentPresetVersionDiff:
        """Return a structured diff between two preset versions."""
        if base_version.preset_id != compare_version.preset_id:
            raise TracecatValidationError("Can only compare versions for one preset")

        scalar_changes: list[ScalarFieldChange] = []
        base_inherits = is_inherited_model(
            base_version.model_name, base_version.model_provider
        )
        compare_inherits = is_inherited_model(
            compare_version.model_name, compare_version.model_provider
        )
        if base_inherits != compare_inherits:
            scalar_changes.append(
                ScalarFieldChange(
                    field="inherit_default_model",
                    old_value=base_inherits,
                    new_value=compare_inherits,
                )
            )
        for field in (
            "model_name",
            "model_provider",
            "catalog_id",
            "base_url",
            "output_type",
            "retries",
            "reasoning_effort",
            "enable_internet_access",
            "agents",
        ):
            old_value = getattr(base_version, field)
            new_value = getattr(compare_version, field)
            if field in ("model_name", "model_provider"):
                old_value = exposed_preset_model_field(
                    old_value, inherit_default_model=base_inherits
                )
                new_value = exposed_preset_model_field(
                    new_value, inherit_default_model=compare_inherits
                )
            if old_value != new_value:
                scalar_changes.append(
                    ScalarFieldChange(
                        field=field,
                        old_value=old_value,
                        new_value=new_value,
                    )
                )

        list_changes: list[StringListFieldChange] = []
        for field in ("actions", "namespaces", "mcp_integrations"):
            base_values = set(getattr(base_version, field) or [])
            compare_values = set(getattr(compare_version, field) or [])
            added = sorted(compare_values - base_values)
            removed = sorted(base_values - compare_values)
            if added or removed:
                list_changes.append(
                    StringListFieldChange(
                        field=field,
                        added=added,
                        removed=removed,
                    )
                )

        tool_approval_changes: list[ToolApprovalFieldChange] = []
        base_approvals = base_version.tool_approvals or {}
        compare_approvals = compare_version.tool_approvals or {}
        for tool in sorted(set(base_approvals) | set(compare_approvals)):
            old_value = base_approvals.get(tool)
            new_value = compare_approvals.get(tool)
            if old_value != new_value:
                tool_approval_changes.append(
                    ToolApprovalFieldChange(
                        tool=tool,
                        old_value=old_value,
                        new_value=new_value,
                    )
                )

        tool_tunnel_changes: list[ToolTunnelFieldChange] = []
        base_tunnels = base_version.tool_tunnels or {}
        compare_tunnels = compare_version.tool_tunnels or {}
        for tool in sorted(set(base_tunnels) | set(compare_tunnels)):
            old_tunnel = base_tunnels.get(tool)
            new_tunnel = compare_tunnels.get(tool)
            if old_tunnel != new_tunnel:
                tool_tunnel_changes.append(
                    ToolTunnelFieldChange(
                        tool=tool,
                        old_value=old_tunnel,
                        new_value=new_tunnel,
                    )
                )

        base_resources = set(await self.resources.for_version(base_version.id))
        compare_resources = set(await self.resources.for_version(compare_version.id))
        if base_resources != compare_resources:
            base_keys, compare_keys = (
                {f"{b.kind}:{b.resource_id}:{b.access}" for b in resources}
                for resources in (base_resources, compare_resources)
            )
            list_changes.append(
                StringListFieldChange(
                    field="resource_bindings",
                    added=sorted(compare_keys - base_keys),
                    removed=sorted(base_keys - compare_keys),
                )
            )

        skill_changes = await self._compare_version_skill_bindings(
            base_version.id,
            compare_version.id,
        )
        instructions_changed = base_version.instructions != compare_version.instructions
        total_changes = (
            int(instructions_changed)
            + len(scalar_changes)
            + len(list_changes)
            + len(tool_approval_changes)
            + len(tool_tunnel_changes)
            + len(skill_changes)
        )

        return AgentPresetVersionDiff(
            base_version_id=base_version.id,
            base_version=base_version.version,
            compare_version_id=compare_version.id,
            compare_version=compare_version.version,
            instructions_changed=instructions_changed,
            base_instructions=base_version.instructions,
            compare_instructions=compare_version.instructions,
            scalar_changes=scalar_changes,
            list_changes=list_changes,
            tool_approval_changes=tool_approval_changes,
            tool_tunnel_changes=tool_tunnel_changes,
            skill_changes=skill_changes,
            total_changes=total_changes,
        )

    async def _resolve_version_model(
        self, version: AgentPresetVersion
    ) -> tuple[str, str, uuid.UUID | None, str | None]:
        """Resolve the runtime model for a preset version.

        When the version stores the inherited-model sentinel pair, reads the organization's
        default model and verifies it is enabled for this workspace.

        Raises:
            PresetDefaultModelUnavailableError: When the preset inherits the
                default model and no default is configured or enabled here.
            TracecatValidationError: When an explicit-model version is missing
                stored model fields.
        """
        if is_inherited_model(version.model_name, version.model_provider):
            org_default = await resolve_org_default_model(
                self.session, self.organization_id
            )
            if org_default is None:
                raise PresetDefaultModelUnavailableError(
                    "This agent uses the workspace default model, but your "
                    "organization has no default model set. Choose a default "
                    "model in organization agent settings.",
                    detail={"code": "default_model_not_set"},
                )
            access_service = AgentModelAccessService(
                session=self.session, role=self.role
            )
            if not await access_service.is_catalog_enabled(
                org_default.id, workspace_id=self.workspace_id
            ):
                raise PresetDefaultModelUnavailableError(
                    f"This agent uses the workspace default model "
                    f"({org_default.model_provider} / {org_default.model_name}), "
                    f"which is not enabled for this workspace. Enable it in "
                    f"workspace agent model settings.",
                    detail={
                        "code": "default_model_not_enabled",
                        "model_name": org_default.model_name,
                        "model_provider": org_default.model_provider,
                    },
                )
            return (
                org_default.model_name,
                org_default.model_provider,
                org_default.id,
                None,
            )
        if (
            not version.model_name
            or not version.model_provider
            or version.model_name == INHERITED_MODEL_SENTINEL
            or version.model_provider == INHERITED_MODEL_SENTINEL
        ):
            raise TracecatValidationError(
                "Agent preset is missing model configuration",
                detail={"code": "preset_model_missing"},
            )
        return (
            version.model_name,
            version.model_provider,
            version.catalog_id,
            version.base_url,
        )

    async def _version_to_agent_config(
        self,
        version: AgentPresetVersion,
        *,
        resolve_dependencies_from_heads: bool = True,
        prune_tool_tunnels: bool = True,
        environment: str = DEFAULT_SECRETS_ENVIRONMENT,
        resolve_subagents: bool = True,
    ) -> AgentConfig:
        # Resolve the runtime model first so an inheriting preset with no
        # usable default fails with a clear coded error right away.
        (
            model_name,
            model_provider,
            catalog_id,
            base_url,
        ) = await self._resolve_version_model(version)
        # Resolve refs only — no headers / stdio env. The resulting
        # AgentConfig is safe to cross Temporal boundaries. Trusted callers
        # (build_tool_definitions, trusted MCP server) re-resolve secrets
        # per use via resolve_mcp_integration_secrets.
        resolved_skills = await self.skills.get_resolved_skill_refs_for_preset_version(
            version.id,
            use_latest_versions=resolve_dependencies_from_heads,
        )
        resolved_skills = await gate_resolved_skills(
            self.session,
            self.role,
            preset_id=version.preset_id,
            resolved_skills=resolved_skills,
            environment=environment,
        )
        inputs = self._tool_inputs(
            version, [skill.skill_version_id for skill in resolved_skills]
        )
        metadata = await self.skill_tools.load_metadata(
            inputs.skill_version_ids, mcp_integration_ids=inputs.mcp_integrations
        )
        self._select_mcp_integrations(
            inputs.mcp_integrations, list(metadata.integrations.values())
        )
        await self.skill_tools.validate_dependencies(
            preset_version_id=version.id,
            resolved_skills=resolved_skills,
            metadata=metadata,
        )
        policy = await self.tool_policy.resolve(inputs, metadata)
        resource_bindings = await self.resources.effective(
            await self.resources.for_version(version.id),
            inputs.skill_version_ids,
            model_provider=model_provider,
        )
        self._validate_effective_tool_count(policy, resource_bindings)
        mcp_servers = self._resolve_tool_mcp_grants(
            policy.mcp_grants, metadata.integrations
        )
        model_settings: dict[str, Any] = {}
        duplicate_skill_names = sorted(
            name
            for name, count in Counter(
                resolved_skill.skill_name for resolved_skill in resolved_skills
            ).items()
            if count > 1
        )
        if duplicate_skill_names:
            raise TracecatValidationError(
                "Resolved preset version contains duplicate skill names",
                detail={
                    "code": "duplicate_skill_names",
                    "skill_names": duplicate_skill_names,
                    "preset_version_id": str(version.id),
                },
            )
        effective_actions = list(policy.actions)
        agents = AgentSubagentsConfig.model_validate(version.agents)
        if resolve_dependencies_from_heads and resolve_subagents and agents.subagents:
            resolved_agents = await resolve_agents_config(
                self,
                agents=agents,
                parent_preset_id=version.preset_id,
                include_runtime_config=False,
                follow_latest_versions=True,
                supports_subagent_approvals=subagent_approvals_available(),
            )
            binding = resolved_agents.to_agents_binding()
            agents = AgentSubagentsConfig(
                subagents=list(binding.subagents),
            )
        return AgentConfig(
            model_name=model_name,
            model_provider=model_provider,
            catalog_id=catalog_id,
            base_url=base_url,
            instructions=version.instructions,
            output_type=cast(OutputType | None, version.output_type),
            actions=effective_actions or None,
            # Keep the policy at the tool-build boundary as well as applying it
            # to the combined preset and skill grants above.
            namespaces=version.namespaces,
            tool_approvals=policy.tool_approvals or None,
            # A skill published after this version can drop a tunneled tool;
            # its stale tunnel must not fail the run.
            tool_tunnels=(
                granted_tool_tunnels(version.tool_tunnels, granted=policy.actions)
                if prune_tool_tunnels
                else version.tool_tunnels or None
            ),
            mcp_servers=mcp_servers,
            agents=agents,
            retries=version.retries,
            model_settings=model_settings,
            reasoning_effort=version.reasoning_effort,
            enable_internet_access=version.enable_internet_access
            or policy.requires_internet_access,
            resolved_skills=resolved_skills,
            resource_bindings=resource_bindings or None,
        )

    async def publish_preset_head(
        self,
        preset: AgentPreset,
        *,
        preset_locked: bool = False,
        binding_specs: Sequence[SkillBindingSpec] | None = None,
        resource_bindings: Sequence[ResourceBinding] | None = None,
    ) -> AgentPresetVersion:
        """Publish the current head without committing the caller's transaction.

        ``resource_bindings`` replaces the bound tables and cases; when omitted
        the new version keeps the current version's.
        """

        version = await self._create_version_from_preset(
            preset,
            preset_locked=preset_locked,
            binding_specs=binding_specs,
            resource_bindings=resource_bindings,
        )
        preset.current_version_id = version.id
        self.session.add(preset)
        await self.session.flush()
        return version

    async def reconcile_and_publish_head(
        self,
        preset: AgentPreset,
        *,
        binding_specs: Sequence[SkillBindingSpec],
    ) -> AgentPresetVersion:
        """Reconcile mutable bindings and publish the identical preset head.

        The caller owns the surrounding transaction. If the selected immutable
        version already matches the desired head, this only repairs the mutable
        binding projection and returns that version.
        """

        # A managed rollout keeps the customer's own skills on the preset.
        binding_specs = with_customer_skill_bindings(preset.id, binding_specs)
        await self._replace_head_skill_bindings(
            preset.id,
            binding_specs=binding_specs,
        )
        current_version = None
        if preset.current_version_id is not None:
            current_version = await self.get_version(preset.current_version_id)
        if current_version is not None and await self.version_matches_preset_head(
            current_version,
            preset,
            binding_specs=binding_specs,
        ):
            return current_version
        return await self.publish_preset_head(
            preset,
            binding_specs=binding_specs,
        )

    async def version_matches_preset_head(
        self,
        version: AgentPresetVersion,
        preset: AgentPreset,
        *,
        binding_specs: Sequence[SkillBindingSpec],
    ) -> bool:
        """Return whether ``version`` captures the current publishable head."""

        if any(
            getattr(version, field) != getattr(preset, field)
            for field in self.EXECUTION_FIELDS
        ):
            return False
        stmt = select(
            AgentPresetVersionSkill.skill_id,
            AgentPresetVersionSkill.skill_version_id,
        ).where(
            AgentPresetVersionSkill.workspace_id == self.workspace_id,
            AgentPresetVersionSkill.preset_version_id == version.id,
        )
        version_bindings = sorted(
            SkillBindingSpec(skill_id, skill_version_id)
            for skill_id, skill_version_id in (
                await self.session.execute(stmt)
            ).tuples()
        )
        return version_bindings == sorted(binding_specs)

    async def _version_skill_ids(self, version_id: uuid.UUID | None) -> set[uuid.UUID]:
        """Skills attached to a version; none before the first version."""
        if version_id is None:
            return set()
        result = await self.session.execute(
            select(AgentPresetVersionSkill.skill_id).where(
                AgentPresetVersionSkill.workspace_id == self.workspace_id,
                AgentPresetVersionSkill.preset_version_id == version_id,
            )
        )
        return set(result.scalars().all())

    async def _create_version_from_preset(
        self,
        preset: AgentPreset,
        *,
        preset_locked: bool = False,
        binding_specs: Sequence[SkillBindingSpec] | None = None,
        resource_bindings: Sequence[ResourceBinding] | None = None,
    ) -> AgentPresetVersion:
        """Create and flush a new immutable version from the preset head.

        Skills attached since the previous version must find their declared
        tables and cases, and the caller must be able to bind them;
        carried-over skills drop missing ones instead.
        """
        if not preset_locked:
            await self._lock_preset_row(preset.id)
        if resource_bindings is None:
            resource_bindings = await self.resources.for_version(
                preset.current_version_id
            )
        resolved_binding_specs = (
            list(binding_specs)
            if binding_specs is not None
            else await self._resolve_head_skill_binding_specs(
                preset.id,
                for_update=True,
            )
        )
        policy = (
            await self.tool_policy.resolve_many(
                [
                    self._tool_inputs(
                        preset,
                        [
                            binding.skill_version_id
                            for binding in resolved_binding_specs
                        ],
                    )
                ]
            )
        )[preset.id]
        previous_skill_ids = await self._version_skill_ids(preset.current_version_id)
        self._validate_effective_tool_count(
            policy,
            await self.resources.effective(
                resource_bindings,
                [binding.skill_version_id for binding in resolved_binding_specs],
                model_provider=preset.model_provider,
                attached_skill_version_ids={
                    binding.skill_version_id
                    for binding in resolved_binding_specs
                    if binding.skill_id not in previous_skill_ids
                },
            ),
        )
        preset.enable_internet_access = (
            preset.enable_internet_access or policy.requires_internet_access
        )
        await self._validate_unique_skill_binding_names(
            resolved_binding_specs,
            preset_id=preset.id,
        )
        stmt = (
            select(AgentPresetVersion.version)
            .where(
                AgentPresetVersion.workspace_id == self.workspace_id,
                AgentPresetVersion.preset_id == preset.id,
            )
            .order_by(AgentPresetVersion.version.desc())
            .limit(1)
        )
        result = await self.session.execute(stmt)
        current_version = result.scalar_one_or_none()
        next_version = (current_version or 0) + 1

        preset.agents = AgentSubagentsConfig.model_validate(preset.agents).model_dump(
            mode="json"
        )
        version = AgentPresetVersion(
            workspace_id=self.workspace_id,
            preset_id=preset.id,
            version=next_version,
            instructions=preset.instructions,
            model_name=preset.model_name,
            model_provider=preset.model_provider,
            catalog_id=preset.catalog_id,
            base_url=preset.base_url,
            output_type=preset.output_type,
            actions=preset.actions,
            namespaces=preset.namespaces,
            tool_approvals=preset.tool_approvals,
            tool_tunnels=preset.tool_tunnels,
            mcp_integrations=preset.mcp_integrations,
            agents=preset.agents,
            retries=preset.retries,
            reasoning_effort=preset.reasoning_effort,
            enable_internet_access=preset.enable_internet_access,
        )
        self.session.add(version)
        await self.session.flush()
        await self._snapshot_version_skill_bindings(
            preset.id,
            version.id,
            binding_specs=resolved_binding_specs,
        )
        self.resources.snapshot(version.id, resource_bindings)
        await self.session.flush()
        return version

    def _sync_preset_head_from_version(
        self,
        preset: AgentPreset,
        version: AgentPresetVersion,
        *,
        agents: dict[str, Any],
    ) -> None:
        """Copy versioned execution fields onto the mutable preset head."""
        preset.instructions = version.instructions
        preset.model_name = version.model_name
        preset.model_provider = version.model_provider
        preset.catalog_id = version.catalog_id
        preset.base_url = version.base_url
        preset.output_type = version.output_type
        preset.actions = version.actions
        preset.namespaces = version.namespaces
        preset.tool_approvals = version.tool_approvals
        preset.tool_tunnels = version.tool_tunnels
        preset.mcp_integrations = version.mcp_integrations
        preset.agents = agents
        preset.retries = version.retries
        preset.reasoning_effort = version.reasoning_effort
        preset.enable_internet_access = version.enable_internet_access
