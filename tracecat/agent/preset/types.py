"""Internal types for agent preset services."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple

from pydantic import BaseModel

if TYPE_CHECKING:
    from tracecat.agent.common.types import MCPStdioServerConfig
    from tracecat.agent.preset.activities import CustomModelProviderConfigResult
    from tracecat.agent.skill.types import SkillMcpGrant
    from tracecat.integrations.schemas import MCPToolSummary


@dataclass(frozen=True, slots=True)
class ProviderRuntimeConfig:
    """A config's checked provider credentials, as its run uses them."""

    catalog_id: uuid.UUID | None
    """The catalog row the run keeps."""
    endpoint: CustomModelProviderConfigResult | None
    """A gateway provider's endpoint; None for other providers."""


class AgentPresetVersionRef(BaseModel):
    """A preset and the version of it an agent runs."""

    preset_id: uuid.UUID
    preset_version_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class StdioMCPIntegrationSnapshot:
    """A stdio integration's config, tool policy and env from one row read."""

    config: MCPStdioServerConfig
    tools: dict[str, MCPToolSummary]
    env: dict[str, str] | None = field(repr=False)
    """Resolved process env, credentials included; None when not requested."""


class SkillBindingSpec(NamedTuple):
    """Comparable key for one skill binding on a preset head."""

    skill_id: uuid.UUID
    skill_version_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class PresetToolSource:
    """A tool declaration and its origin, retained through policy evaluation."""

    tool_id: str
    skill_id: uuid.UUID | None = None
    skill_name: str | None = None


@dataclass(frozen=True, slots=True)
class PresetToolInputs:
    """Authored inputs and exact skill versions for one policy evaluation."""

    key: uuid.UUID
    actions: Sequence[str]
    namespaces: Sequence[str]
    mcp_integrations: Sequence[str]
    tool_approvals: Mapping[str, bool]
    skill_version_ids: Sequence[uuid.UUID]


@dataclass(frozen=True, slots=True)
class EffectivePresetTools:
    """Combined tool grants after applying source-independent preset policies."""

    actions: tuple[str, ...]
    skill_actions: tuple[str, ...]
    mcp_grants: tuple[SkillMcpGrant, ...]
    mcp_slugs: tuple[str, ...]
    tool_approvals: dict[str, bool]
    requires_internet_access: bool
    blocked_tools: tuple[PresetToolSource, ...]
    internet_sources: tuple[PresetToolSource, ...]
