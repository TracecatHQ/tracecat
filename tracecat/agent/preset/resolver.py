"""Shared resolver for preset-backed subagent configurations."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, Field, model_validator

from tracecat.agent.preset.types import EffectivePresetTools
from tracecat.agent.subagents import (
    AgentSubagentsConfig,
    AttachedSubagentRef,
    ResolvedAgentsConfig,
    ResolvedAttachedSubagentRef,
    has_manual_tool_approvals,
    normalize_deprecated_agents_enabled,
    validate_subagent_alias,
)
from tracecat.agent.workflow_config import agent_config_to_payload
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.exceptions import TracecatValidationError
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT

if TYPE_CHECKING:
    from tracecat.agent.types import AgentConfig
    from tracecat.db.models import AgentPreset, AgentPresetVersion


class AgentPresetResolutionService(Protocol):
    def resolve_preset_tool_policy(
        self, version: AgentPresetVersion, *, use_latest_skill_versions: bool = True
    ) -> Awaitable[EffectivePresetTools]: ...

    def resolve_agent_preset_version(
        self,
        *,
        preset_id: uuid.UUID | None = None,
        slug: str | None = None,
        preset_version_id: uuid.UUID | None = None,
        preset_version: int | None = None,
        include_deleted: bool = False,
    ) -> Awaitable[AgentPresetVersion]: ...

    def get_preset(self, preset_id: uuid.UUID) -> Awaitable[AgentPreset | None]: ...

    def resolve_agent_preset_config(
        self,
        *,
        preset_id: uuid.UUID | None = None,
        slug: str | None = None,
        preset_version_id: uuid.UUID | None = None,
        preset_version: int | None = None,
        resolve_dependencies_from_heads: bool = True,
        include_deleted: bool = False,
        environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    ) -> Awaitable[AgentConfig]: ...


class ResolvedSubagentConfig(BaseModel):
    """Runtime-ready resolved subagent configuration."""

    binding: ResolvedAttachedSubagentRef
    description: str
    prompt: str
    config: AgentConfigPayload

    @property
    def alias(self) -> str:
        return self.binding.alias

    @property
    def max_turns(self) -> int | None:
        return self.binding.max_turns


class ResolvedSubagentResolution(BaseModel):
    """Resolved subagent binding with optional runtime payload fields."""

    binding: ResolvedAttachedSubagentRef
    description: str | None = None
    prompt: str | None = None
    config: AgentConfigPayload | None = None

    def require_runtime_config(self) -> ResolvedSubagentConfig:
        if self.description is None or self.prompt is None or self.config is None:
            raise ValueError("Resolved subagent is missing runtime configuration")
        return ResolvedSubagentConfig(
            binding=self.binding,
            description=self.description,
            prompt=self.prompt,
            config=self.config,
        )


class ResolvedAgentsConfigResult(BaseModel):
    """Resolved preset-backed subagent bindings."""

    subagents: list[ResolvedSubagentResolution] = Field(default_factory=list)

    def to_agents_binding(self) -> ResolvedAgentsConfig:
        return ResolvedAgentsConfig(
            subagents=[subagent.binding for subagent in self.subagents],
        )

    def to_runtime_config(self) -> ResolvedAgentsRuntimeConfig:
        return ResolvedAgentsRuntimeConfig(
            subagents=[
                subagent.require_runtime_config() for subagent in self.subagents
            ],
        )


class ResolvedAgentsRuntimeConfig(BaseModel):
    """Runtime-ready resolved preset-backed subagent config."""

    # Temporal activity results must remain readable by older workflow workers.
    enabled: bool = Field(
        default=True, deprecated="Always enabled; this field is ignored."
    )
    subagents: list[ResolvedSubagentConfig] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_enabled(cls, data: Any) -> Any:
        return normalize_deprecated_agents_enabled(data)

    def to_agents_binding(self) -> ResolvedAgentsConfig:
        return ResolvedAgentsConfig(
            subagents=[subagent.binding for subagent in self.subagents],
        )


async def resolve_agents_config(
    service: AgentPresetResolutionService,
    *,
    agents: AgentSubagentsConfig | dict[str, Any] | None,
    parent_preset_id: uuid.UUID | None = None,
    parent_slug: str | None = None,
    include_runtime_config: bool = False,
    follow_latest_versions: bool = False,
    supports_subagent_approvals: bool = False,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> ResolvedAgentsConfigResult:
    """Resolve and validate preset-backed subagent refs.

    Args:
        service: Reads preset versions, policies, and configs.
        agents: The subagent refs to resolve.
        parent_preset_id: The parent's preset, which a ref may not reference.
        parent_slug: The parent's slug, which a ref may not reference.
        include_runtime_config: Also resolve each subagent's runtime config.
        follow_latest_versions: Resolve each ref's current version, not its pin.
        supports_subagent_approvals: Whether the caller supports approval-gated
            subagents. Runtime callers must hold their requests for a decision
            in the parent turn; authoring callers use available backend support.
        environment: Secrets environment used when resolving subagent runtime
            configs and gating built-in skills.
    """

    config = AgentSubagentsConfig.model_validate({} if agents is None else agents)
    aliases: set[str] = set()
    resolved_subagents: list[ResolvedSubagentResolution] = []
    for ref in config.subagents:
        alias = ref.alias
        try:
            validate_subagent_alias(alias)
        except ValueError as err:
            raise TracecatValidationError(str(err)) from err
        if alias in aliases:
            raise TracecatValidationError(
                f"Duplicate subagent alias '{alias}' in agents config"
            )
        aliases.add(alias)

        # Resolved refs carry immutable preset/version UUIDs; unresolved refs
        # only carry a slug + optional version int. Matching narrows the union
        # so we read the right identifiers without runtime getattr() lookups.
        # Order matters: ResolvedAttachedSubagentRef subclasses
        # AttachedSubagentRef, so the resolved case must come first or resolved
        # refs would silently fall into the base-class branch.
        match ref:
            case ResolvedAttachedSubagentRef(
                preset_id=preset_id, preset_version_id=preset_version_id
            ):
                # Persisted ref has stable UUIDs to resolve against.
                if follow_latest_versions:
                    # Pinned identity, but the caller wants the newest version.
                    version = await service.resolve_agent_preset_version(
                        preset_id=preset_id,
                        include_deleted=True,
                    )
                else:
                    # Resolve the exact persisted version.
                    version = await service.resolve_agent_preset_version(
                        preset_version_id=preset_version_id,
                        include_deleted=True,
                    )
            case AttachedSubagentRef(preset=preset_slug, preset_version=preset_version):
                # Unresolved ref has no persisted UUID; resolve by slug.
                preset_version_id = None
                if follow_latest_versions:
                    version = await service.resolve_agent_preset_version(
                        slug=preset_slug
                    )
                else:
                    version = await service.resolve_agent_preset_version(
                        slug=preset_slug,
                        preset_version=preset_version,
                    )
        references_parent_id = (
            parent_preset_id is not None and version.preset_id == parent_preset_id
        )
        references_parent_slug = (
            preset_version_id is None
            and parent_slug is not None
            and ref.preset == parent_slug
        )
        if references_parent_id or references_parent_slug:
            raise TracecatValidationError("Agent presets cannot reference themselves")

        child_agents = AgentSubagentsConfig.model_validate(version.agents)
        if child_agents.subagents:
            raise TracecatValidationError(
                f"Subagent preset '{ref.preset}' cannot define its own agents in v1"
            )

        binding = ResolvedAttachedSubagentRef(
            preset=ref.preset,
            preset_version=version.version,
            name=ref.name,
            description=ref.description,
            max_turns=ref.max_turns,
            preset_id=version.preset_id,
            preset_version_id=version.id,
        )
        if include_runtime_config:
            # resolve_agent_preset_config already resolves the child's tool
            # policy with the same head-following setting; reuse its
            # tool_approvals instead of running resolve_preset_tool_policy twice.
            child_config = await service.resolve_agent_preset_config(
                preset_version_id=version.id,
                resolve_dependencies_from_heads=follow_latest_versions,
                include_deleted=True,
                environment=environment,
            )
            if not supports_subagent_approvals and has_manual_tool_approvals(
                child_config.tool_approvals
            ):
                raise TracecatValidationError(
                    f"Subagent preset '{ref.preset}' uses manual approvals, "
                    "which are not supported for subagents yet."
                )
            preset = (
                None if ref.description else await service.get_preset(version.preset_id)
            )
            description = (
                ref.description
                or (preset.description if preset is not None else None)
                or f"Use for tasks assigned to the {alias} specialist."
            )
            resolved_subagents.append(
                ResolvedSubagentResolution(
                    binding=binding,
                    description=description,
                    prompt=build_subagent_prompt(child_config.instructions),
                    config=agent_config_to_payload(child_config),
                )
            )
        else:
            if not supports_subagent_approvals:
                tool_policy = await service.resolve_preset_tool_policy(
                    version, use_latest_skill_versions=follow_latest_versions
                )
                if has_manual_tool_approvals(tool_policy.tool_approvals):
                    raise TracecatValidationError(
                        f"Subagent preset '{ref.preset}' uses manual approvals, "
                        "which are not supported for subagents yet."
                    )
            resolved_subagents.append(ResolvedSubagentResolution(binding=binding))

    return ResolvedAgentsConfigResult(subagents=resolved_subagents)


def build_subagent_prompt(instructions: str | None) -> str:
    base = (
        "If asked about your identity, you are a Tracecat automation subagent. "
        "Complete only the delegated subtask and return a concise final result to the parent agent."
    )
    return f"{base}\n\n{instructions}" if instructions else base
