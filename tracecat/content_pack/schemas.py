"""API models for the content pack status."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from tracecat.content_pack.types import ConnectionStatus, ModelUnavailableReason
from tracecat.workspace_sync.enums import SyncResourceType


class ConnectionTestOutcome(StrEnum):
    """Advisory connection test outcome. Never changes Configured/Ready status."""

    OK = "ok"
    AUTH_FAILED = "auth_failed"
    ERROR = "error"
    NOT_CONFIGURED = "not_configured"


class ConnectionTestRequest(BaseModel):
    """Optional candidate credentials/settings to test before saving."""

    auth_id: str | None = Field(default=None)
    secret_values: dict[str, str] = Field(default_factory=dict)
    setting_values: dict[str, str] = Field(default_factory=dict)
    persist: bool = Field(
        default=True,
        description=(
            "Persist this result as the connection's last test on the workspace "
            "(set false for unsaved pre-save probes)."
        ),
    )


class ConnectionTestRead(BaseModel):
    """Result of one advisory connection test (cheap read call to the vendor)."""

    connection_id: str
    outcome: ConnectionTestOutcome
    definitive_auth_failure: bool = Field(default=False)
    http_status: int | None = Field(default=None)
    message: str
    tested_at: datetime


class CategoryRead(BaseModel):
    id: str
    name: str


class ConnectionAuthRead(BaseModel):
    """One auth alternative and whether it is complete."""

    id: str
    name: str
    kind: Literal["secret", "oauth"]
    secret: str | None = Field(default=None)
    keys: list[str] = Field(default_factory=list)
    provider_id: str | None = Field(default=None)
    satisfied: bool
    missing_keys: list[str] = Field(default_factory=list)


class ConnectionSettingRead(BaseModel):
    """One key of the connection's workspace variable."""

    key: str
    name: str
    required: bool
    placeholder: str | None = Field(default=None)
    is_set: bool


class ConnectionRead(BaseModel):
    """A connection's computed status and what it needs."""

    id: str
    name: str
    category: str
    namespace: str
    action_count: int | None = Field(default=None)
    """Registry actions in the vendor's namespace; None when not counted."""
    status: ConnectionStatus
    auth: list[ConnectionAuthRead]
    settings_variable: str | None = Field(default=None)
    settings: list[ConnectionSettingRead] = Field(default_factory=list)
    unlocks_skills: list[str] = Field(default_factory=list)
    unlocks_workflows: list[str] = Field(default_factory=list)
    last_test: ConnectionTestRead | None = Field(default=None)


class SkillStatusRead(BaseModel):
    slug: str
    description: str
    category: str
    connection: str
    tools: list[str]
    active: bool


class AgentSlotRead(BaseModel):
    category: str
    category_name: str
    required: bool
    active_skills: list[str]
    connections: list[str]
    """Connections that can fill this slot."""


class AgentStatusRead(BaseModel):
    slug: str
    name: str
    description: str
    starter_prompt: str = Field(default="")
    installed: bool = Field(default=False)
    ready: bool
    slots: list[AgentSlotRead]
    missing_slots: list[str] = Field(default_factory=list)
    """Required slot categories with no active skill."""
    needs_model: bool = Field(default=False)


class WorkflowScheduleStatusRead(BaseModel):
    """One schedule attached to an installed built-in workflow."""

    id: uuid.UUID
    status: Literal["online", "offline"]
    cron: str | None = Field(default=None)
    every_seconds: float | None = Field(default=None)


class WorkflowStatusRead(BaseModel):
    alias: str
    title: str
    description: str = Field(default="")
    installed: bool = Field(default=False)
    active: bool
    ready: bool = Field(default=False)
    requires: list[str] = Field(default_factory=list)
    missing_connections: list[str] = Field(default_factory=list)
    writes_tables: list[str] = Field(default_factory=list)
    schedules: list[WorkflowScheduleStatusRead] = Field(default_factory=list)
    online: bool = Field(default=False)


class TableStatusRead(BaseModel):
    name: str
    description: str
    columns: list[str]
    filled_by: list[str] = Field(default_factory=list)
    """Active workflows that write to this table."""


class ModelStatusRead(BaseModel):
    """Whether builtin agents can use the organization's default model."""

    ready: bool
    reason: ModelUnavailableReason | None = Field(default=None)
    model_name: str | None = Field(default=None)
    model_provider: str | None = Field(default=None)


class ResourceCollisionRead(BaseModel):
    """A workspace resource whose name collides with a built-in content-pack item."""

    resource_type: SyncResourceType
    identity: str
    display_name: str
    local_id: uuid.UUID


class InstallStatusRead(BaseModel):
    """Which builtin resources exist in the workspace."""

    installed: bool
    """Every builtin skill, agent and table exists as managed content-pack rows."""
    installed_version: str | None = Field(default=None)
    """Lowest deployed content-pack version across installed pack rows, or None."""
    available_version: str | None = Field(default=None)
    """Content-pack version shipped in this image."""
    can_auto_install: bool = Field(default=False)
    """True when this workspace is untouched/fresh and eligible for auto-install."""
    has_managed_target: bool = Field(default=False)
    """True when this workspace is owned by Cloud/managed rollouts (spec 13a)."""
    collisions: list[ResourceCollisionRead] = Field(default_factory=list)
    """Non-pack resources whose names block installing or upgrading the pack."""
    agent_ids: dict[str, uuid.UUID] = Field(default_factory=dict)
    skill_ids: dict[str, uuid.UUID] = Field(default_factory=dict)
    workflow_ids: dict[str, uuid.UUID] = Field(default_factory=dict)
    table_ids: dict[str, uuid.UUID] = Field(default_factory=dict)


class ContentPackRead(BaseModel):
    """The content pack with every status computed for this workspace."""

    version: str
    categories: list[CategoryRead]
    connections: list[ConnectionRead]
    skills: list[SkillStatusRead]
    agents: list[AgentStatusRead]
    workflows: list[WorkflowStatusRead]
    tables: list[TableStatusRead]
    model: ModelStatusRead
    install: InstallStatusRead
