"""Domain types for workspace skills."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tracecat.agent.resources.enums import ResourceAccess
from tracecat.tables.schemas import IDENTIFIER_PATTERN

if TYPE_CHECKING:
    from tracecat.db.models import MCPIntegration, SkillVersion


MAX_SKILL_RESOURCES = 16


class SkillOrigin(StrEnum):
    """Authority that owns a skill, independent of its portable name."""

    PLATFORM = "platform"
    WORKSPACE = "workspace"


@dataclass(frozen=True, slots=True)
class ResolvedSkillRef:
    """Exact published skill version resolved for agent execution."""

    skill_id: uuid.UUID
    skill_name: str
    skill_version_id: uuid.UUID
    manifest_sha256: str
    origin: Literal[SkillOrigin.WORKSPACE] = SkillOrigin.WORKSPACE


@dataclass(frozen=True, slots=True)
class ResolvedSkillMcpTool:
    """Publish-time MCP reference resolved to a non-resurrectable UUID."""

    tool_id: str
    mcp_integration_id: uuid.UUID
    tool_name: str | None


@dataclass(frozen=True, slots=True)
class SkillToolProjection:
    """Validated projection materialized for one immutable skill version."""

    registry_tool_ids: tuple[str, ...] = ()
    mcp_tools: tuple[ResolvedSkillMcpTool, ...] = ()


@dataclass(frozen=True, slots=True)
class SkillMcpGrant:
    """Effective grant for one MCP integration.

    ``tool_names=None`` grants the whole integration. A non-empty frozenset is
    an explicit tool subset.
    """

    mcp_integration_id: uuid.UUID
    tool_names: frozenset[str] | None


@dataclass(frozen=True, slots=True)
class SkillToolMetadata:
    """Loaded declarations and integrations shared within one policy evaluation."""

    versions: Mapping[uuid.UUID, SkillVersion]
    integrations: Mapping[uuid.UUID, MCPIntegration]


class SkillTableResource(BaseModel):
    """A workspace table a skill uses, by its workspace-unique name."""

    model_config = ConfigDict(extra="forbid")

    # Matches table names case-insensitively, as tables store them lowercase.
    name: Annotated[
        str,
        StringConstraints(
            min_length=1, max_length=100, pattern=IDENTIFIER_PATTERN.pattern
        ),
    ]
    access: ResourceAccess = ResourceAccess.READ


class SkillCaseResource(BaseModel):
    """A case a skill uses, by ID."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    access: ResourceAccess = ResourceAccess.READ


class SkillResources(BaseModel):
    """Resources a skill binds; resolved to IDs when an agent runs."""

    model_config = ConfigDict(extra="forbid")

    tables: list[SkillTableResource] = Field(
        default_factory=list, max_length=MAX_SKILL_RESOURCES
    )
    cases: list[SkillCaseResource] = Field(
        default_factory=list, max_length=MAX_SKILL_RESOURCES
    )

    def stored(self) -> StoredSkillResources:
        """Shape kept in ``skill_version.resources``."""
        return {
            "tables": [
                {"name": table.name, "access": table.access} for table in self.tables
            ],
            "cases": [
                {"id": str(case.id), "access": case.access} for case in self.cases
            ],
        }


class StoredSkillTable(TypedDict):
    name: str
    access: ResourceAccess


class StoredSkillCase(TypedDict):
    id: str
    access: ResourceAccess


class StoredSkillResources(TypedDict):
    """``skill_version.resources`` JSONB; read back with ``SkillResources``."""

    tables: list[StoredSkillTable]
    cases: list[StoredSkillCase]
