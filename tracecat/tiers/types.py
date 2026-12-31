"""Type definitions for the tiers module."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, TypedDict

from pydantic import Field

from tracecat.tiers.enums import ConcurrencyLimitName


class EntitlementsDict(TypedDict, total=False):
    """TypedDict for tier entitlements stored in JSONB.

    All keys are optional (total=False) to support partial overrides.
    """

    custom_registry: Annotated[
        bool,
        Field(description="Whether custom registry repositories are enabled"),
    ]
    git_sync: Annotated[bool, Field(description="Whether git sync is enabled")]
    agent_addons: Annotated[
        bool,
        Field(
            description="Whether add-on agent capabilities are enabled"
            " (agent folders, tags, and case agent runs)"
        ),
    ]
    case_addons: Annotated[
        bool,
        Field(
            description="Whether add-on case capabilities are enabled"
            " (dropdowns, durations, tasks, triggers)"
        ),
    ]
    rbac_addons: Annotated[
        bool,
        Field(
            description="Whether RBAC add-ons are enabled"
            " (custom roles, groups, and assignments)"
        ),
    ]
    service_accounts: Annotated[
        bool,
        Field(description="Whether service accounts for API key access are enabled"),
    ]
    workspace_chat: Annotated[
        bool,
        Field(description="Whether Workspace Chat is enabled"),
    ]
    multi_workspace: Annotated[
        bool,
        Field(
            title="Multi-workspace",
            description="Whether multiple workspaces per organization are enabled",
        ),
    ]
    external_secret_stores: Annotated[
        bool,
        Field(
            title="External secret stores",
            description="Whether workspace secrets may reference external"
            " secret stores such as AWS Secrets Manager",
        ),
    ]
    agent_channels: Annotated[
        bool,
        Field(
            title="Agent channels",
            description="Whether agent channels are enabled (agent approvals"
            " and interactions via Slack and Microsoft Teams)",
        ),
    ]
    semantic_search: Annotated[
        bool,
        Field(
            title="Semantic search",
            description="Whether semantic (vector) search over table columns"
            " is enabled",
        ),
    ]
    forms: Annotated[
        bool,
        Field(
            title="Forms",
            description="Whether workflow forms are enabled",
        ),
    ]
    tunnels: Annotated[
        bool,
        Field(
            title="Tunnels",
            description="Whether workspaces may route actions through private"
            " network tunnels such as Pangolin",
        ),
    ]
    agent_runtime_preview: Annotated[
        bool,
        Field(
            title="Agent runtime preview",
            description="Whether agent backends other than the built-in one may be"
            " listed, used to create or fork agent sessions, and used to run"
            " new turns in existing sessions",
        ),
    ]
    agent_runtime_workflows: Annotated[
        bool,
        Field(
            title="Agent runtime for workflows",
            description="Whether workflow agent actions may run on agent backends"
            " other than the built-in one. Takes effect only together with"
            " agent_runtime_preview",
        ),
    ]
    agent_channels_preview: Annotated[
        bool,
        Field(
            title="Agent channels preview",
            description="Whether the organization uses the channel bot API in place"
            " of legacy agent channels",
        ),
    ]
    object_triggers: Annotated[
        bool,
        Field(
            title="Object triggers",
            description="Whether object storage events (S3 object created, over"
            " SNS) may start workflows and agents",
        ),
    ]
    trigger_targets: Annotated[
        bool,
        Field(
            title="Trigger targets",
            description="Whether a schedule, webhook or case trigger may start"
            " targets other than its own workflow, and exist without one",
        ),
    ]
    event_queue: Annotated[
        bool,
        Field(
            title="Event queue",
            description="Whether the organization can group incoming events"
            " before starting workflows or agents",
        ),
    ]
    table_triggers: Annotated[
        bool,
        Field(
            title="Table triggers",
            description="Whether inserted and updated table rows may start"
            " workflows and agents",
        ),
    ]
    custom_branding: Annotated[
        bool,
        Field(
            title="Custom branding",
            description="Whether the organization may set its own logo, primary"
            " colors, and sign-in page terms notice",
        ),
    ]
    custom_views: Annotated[
        bool,
        Field(
            title="Custom views",
            description="Whether users may save custom views of workflow runs and"
            " agent sessions",
        ),
    ]
    case_import_export: Annotated[
        bool,
        Field(
            title="Case import and export",
            description="Whether workspace admins may export cases to a bundle and"
            " import a bundle into a workspace",
        ),
    ]


@dataclass(frozen=True, slots=True)
class ConcurrencyUsage:
    """Observed usage of one concurrency limit.

    Attributes:
        in_use: Units held when read. A ``for_each`` action holds one unit per
            parallel item.
        observed_at: When the usage was read.
    """

    in_use: int
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class TierLimitChange:
    """One tier field that declared limits change."""

    tier_id: uuid.UUID
    tier_name: str
    field: ConcurrencyLimitName
    old: int | None
    new: int | None
