"""Tier schemas for API request/response models."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from tracecat.core.schemas import Schema
from tracecat.tiers.enums import ConcurrencyLimitName
from tracecat.tiers.types import EntitlementsDict


class EffectiveLimits(Schema):
    """Effective resource limits for an organization.

    Values are resolved from org overrides falling back to tier defaults.
    None means unlimited.
    """

    api_rate_limit: int | None = Field(
        None, description="API rate limit (requests per second). None = unlimited"
    )
    api_burst_capacity: int | None = Field(
        None, description="API burst capacity. None = unlimited"
    )
    max_concurrent_workflows: int | None = Field(
        None, description="Max concurrent running workflows. None = unlimited"
    )
    max_action_executions_per_workflow: int | None = Field(
        None,
        description="Max action executions per workflow run (runtime limit). None = unlimited",
    )
    max_concurrent_actions: int | None = Field(
        None,
        description="Max concurrent action executions across all workflows for an org. None = unlimited",
    )
    max_concurrent_tool_calls: int | None = Field(
        default=None,
        description="Max concurrent agent registry tool calls for an org. None = unlimited",
    )
    max_concurrent_agent_turns: int | None = Field(
        default=None,
        description="Max concurrent running agent turns for an org. None = unlimited",
    )


class ConcurrencyLimitRead(Schema):
    """One per-organization concurrency limit with its observed usage."""

    name: ConcurrencyLimitName = Field(..., description="The limit's tier field name")
    limit: int | None = Field(
        default=None, description="Effective limit. None = unlimited"
    )
    in_use: int | None = Field(
        default=None,
        description="Units in use when read. None = unknown (not zero)",
    )
    observed_at: datetime | None = Field(
        default=None,
        description="When usage was read. None when usage is unknown",
    )


class OrganizationLimitsRead(Schema):
    """Concurrency limits and observed usage for the current organization."""

    concurrency: list[ConcurrencyLimitRead] = Field(
        ..., description="Each concurrency limit with its observed usage"
    )


class EffectiveEntitlements(Schema):
    """Effective feature entitlements for an organization.

    Values are resolved from org overrides falling back to tier defaults.
    """

    custom_registry: bool = Field(
        default=False, description="Whether custom registry repositories are enabled"
    )
    git_sync: bool = Field(default=False, description="Whether git sync is enabled")
    agent_addons: bool = Field(
        default=False,
        description="Whether add-on agent capabilities are enabled"
        " (agent folders, tags, and case agent runs)",
    )
    case_addons: bool = Field(
        default=False,
        description="Whether add-on case capabilities are enabled"
        " (dropdowns, durations, tasks, triggers)",
    )
    rbac_addons: bool = Field(
        default=False,
        description="Whether RBAC add-ons are enabled"
        " (custom roles, groups, and assignments)",
    )
    service_accounts: bool = Field(
        default=False,
        description="Whether service accounts for API key access are enabled",
    )
    workspace_chat: bool = Field(
        default=False,
        description="Whether Workspace Chat is enabled",
    )
    multi_workspace: bool = Field(
        default=False,
        title="Multi-workspace",
        description="Whether multiple workspaces per organization are enabled",
    )
    external_secret_stores: bool = Field(
        default=False,
        title="External secret stores",
        description="Whether workspace secrets may reference external"
        " secret stores such as AWS Secrets Manager",
    )
    agent_channels: bool = Field(
        default=False,
        title="Agent channels",
        description="Whether agent channels are enabled (agent approvals"
        " and interactions via Slack and Microsoft Teams)",
    )
    semantic_search: bool = Field(
        default=False,
        title="Semantic search",
        description="Whether semantic (vector) search over table columns is enabled",
    )
    forms: bool = Field(
        default=False,
        title="Forms",
        description="Whether workflow forms are enabled",
    )
    tunnels: bool = Field(
        default=False,
        title="Tunnels",
        description="Whether workspaces may route actions through private"
        " network tunnels such as Pangolin",
    )
    agent_runtime_preview: bool = Field(
        default=False,
        title="Agent runtime preview",
        description="Whether agent backends other than the built-in one may be"
        " listed, used to create or fork agent sessions, and used to run"
        " new turns in existing sessions",
    )
    agent_runtime_workflows: bool = Field(
        default=False,
        title="Agent runtime for workflows",
        description="Whether workflow agent actions may run on agent backends"
        " other than the built-in one. Takes effect only together with"
        " agent_runtime_preview",
    )
    agent_channels_preview: bool = Field(
        default=False,
        title="Agent channels preview",
        description="Whether the organization uses the channel bot API in place"
        " of legacy agent channels",
    )
    object_triggers: bool = Field(
        default=False,
        title="Object triggers",
        description="Whether object storage events (S3 object created, over"
        " SNS) may start workflows and agents",
    )
    trigger_targets: bool = Field(
        default=False,
        title="Trigger targets",
        description="Whether a schedule, webhook or case trigger may start"
        " targets other than its own workflow, and exist without one",
    )
    event_queue: bool = Field(
        default=False,
        title="Event queue",
        description="Whether the organization can group incoming events before"
        " starting workflows or agents",
    )
    table_triggers: bool = Field(
        default=False,
        title="Table triggers",
        description="Whether inserted and updated table rows may start"
        " workflows and agents",
    )
    custom_branding: bool = Field(
        default=False,
        title="Custom branding",
        description="Whether the organization may set its own logo, primary"
        " colors, and sign-in page terms notice",
    )
    custom_views: bool = Field(
        default=False,
        title="Custom views",
        description="Whether users may save custom views of workflow runs and"
        " agent sessions",
    )
    case_import_export: bool = Field(
        default=False,
        title="Case import and export",
        description="Whether workspace admins may export cases to a bundle and"
        " import a bundle into a workspace",
    )


class TierRead(Schema):
    """Tier response schema."""

    id: uuid.UUID
    display_name: str
    max_concurrent_workflows: int | None
    max_action_executions_per_workflow: int | None
    max_concurrent_actions: int | None
    max_concurrent_tool_calls: int | None
    max_concurrent_agent_turns: int | None
    api_rate_limit: int | None
    api_burst_capacity: int | None
    entitlements: EntitlementsDict
    is_default: bool
    sort_order: int
    is_active: bool
    created_at: datetime
    updated_at: datetime


class TierCreate(Schema):
    """Create tier request."""

    display_name: str = Field(..., min_length=1, max_length=255)
    max_concurrent_workflows: PositiveInt | None = None
    max_action_executions_per_workflow: int | None = None
    max_concurrent_actions: PositiveInt | None = None
    max_concurrent_tool_calls: PositiveInt | None = None
    max_concurrent_agent_turns: PositiveInt | None = None
    api_rate_limit: int | None = None
    api_burst_capacity: int | None = None
    entitlements: EntitlementsDict = Field(default={})
    is_default: bool = False
    sort_order: int = 0


class TierUpdate(Schema):
    """Update tier request."""

    display_name: str | None = Field(None, min_length=1, max_length=255)
    max_concurrent_workflows: PositiveInt | None = None
    max_action_executions_per_workflow: int | None = None
    max_concurrent_actions: PositiveInt | None = None
    max_concurrent_tool_calls: PositiveInt | None = None
    max_concurrent_agent_turns: PositiveInt | None = None
    api_rate_limit: int | None = None
    api_burst_capacity: int | None = None
    entitlements: EntitlementsDict | None = None
    is_default: bool | None = None
    sort_order: int | None = None
    is_active: bool | None = None


class OrganizationTierRead(Schema):
    """Organization tier assignment response."""

    id: uuid.UUID
    organization_id: uuid.UUID
    tier_id: uuid.UUID
    max_concurrent_workflows: int | None
    max_action_executions_per_workflow: int | None
    max_concurrent_actions: int | None
    max_concurrent_tool_calls: int | None
    max_concurrent_agent_turns: int | None
    api_rate_limit: int | None
    api_burst_capacity: int | None
    entitlement_overrides: EntitlementsDict | None
    stripe_customer_id: str | None
    stripe_subscription_id: str | None
    expires_at: datetime | None
    created_at: datetime
    updated_at: datetime

    # Include resolved tier info
    tier: TierRead | None = None


class OrganizationTierUpdate(Schema):
    """Update organization tier assignment request."""

    tier_id: uuid.UUID | None = None
    max_concurrent_workflows: PositiveInt | None = None
    max_action_executions_per_workflow: int | None = None
    max_concurrent_actions: PositiveInt | None = None
    max_concurrent_tool_calls: PositiveInt | None = None
    max_concurrent_agent_turns: PositiveInt | None = None
    api_rate_limit: int | None = None
    api_burst_capacity: int | None = None
    entitlement_overrides: EntitlementsDict | None = None
    stripe_customer_id: str | None = None
    stripe_subscription_id: str | None = None
    expires_at: datetime | None = None


class DeclaredTierLimits(BaseModel):
    """Concurrency limits a deployment declares for one tier.

    Only fields present in the file are applied. ``null`` sets the field to
    unlimited; a missing field leaves the tier's value as it is. Strict, so a
    quoted number is an error rather than a silent coercion.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    max_concurrent_workflows: PositiveInt | None = Field(default=None)
    max_concurrent_actions: PositiveInt | None = Field(default=None)
    max_concurrent_tool_calls: PositiveInt | None = Field(default=None)
    max_concurrent_agent_turns: PositiveInt | None = Field(default=None)


class DeclaredTierLimitsFile(BaseModel):
    """Tier limits file applied by ``python -m tracecat.tiers.reconcile``.

    ``tiers`` maps a tier's display name (matched case-insensitively) to the
    limits declared for it.
    """

    model_config = ConfigDict(extra="forbid")

    tiers: dict[str, DeclaredTierLimits] = Field(default_factory=dict)
