from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from tracecat.audit.enums import AuditEventActor, AuditEventStatus

AuditSink = Literal["organization", "platform"]
type AuditMetadataValue = str | bool | int | None | list[str]
type AuditMetadata = Mapping[str, AuditMetadataValue]


@dataclass(frozen=True, slots=True)
class AuditSettingsSnapshot:
    """One read of audit settings: URL decoded eagerly, rest kept as raw bytes."""

    sink: AuditSink
    url_value: Any
    ancillary: tuple[tuple[str, bytes, bool], ...] = ()


@dataclass(frozen=True, slots=True)
class AuditWebhookConfig:
    """Validated settings used to assemble an audit webhook delivery."""

    webhook_url: str
    custom_headers: dict[str, str] | None = None
    custom_payload: dict[str, Any] | None = None
    verify_ssl: bool = True
    payload_attribute: str | None = None


AuditAction = Literal[
    "create",
    "read",
    "update",
    "upsert",
    "delete",
    "publish",
    "cancel",
    "terminate",
    "reset",
    "rotate",
    "accept",
    "revoke",
    "resend",
    "sign_in",
    "connect",
    "sync",
    "promote",
    "demote",
    # Managed resources
    "detach",
    "preview",
    "apply",
    # Security enforcement
    "deny",
]
AuditResourceType = Literal[
    "user",
    "security_key",
    "organization",
    "auth",
    "ip_allowlist",
    "workspace",
    "workflow",
    "workflow_execution",
    "schedule",
    "case_trigger",
    "event_source",
    "trigger",
    "trigger_binding",
    "form",
    "form_submission",
    "webhook",
    "webhook_api_key",
    "workspace_variable",
    "workspace_tunnel",
    "tag",
    "table",
    "table_column",
    "organization_setting",
    "secret",
    "organization_secret",
    "organization_secret_store",
    "case",
    "case_comment",
    "case_export_job",
    "case_import_job",
    "agent_catalog",
    "agent_custom_provider",
    "agent_model_access",
    "agent_preset",
    "agent_provider_key",
    "agent_provider_key_binding",
    "agent_session",
    "agent_peer_group",
    "agent_peer_group_member",
    "organization_domain",
    "organization_member",
    "organization_session",
    "organization_invitation",
    "organization_tier",
    "workspace_invitation",
    "service_account",
    "service_account_api_key",
    "mcp_personal_access_token",
    "scim_connection",
    "scim_user",
    "scim_group_mapping",
    "scim_directory",
    # RBAC resources
    "rbac_scope",
    "rbac_role",
    "rbac_group",
    "rbac_group_member",
    "rbac_assignment",
    "rbac_user_assignment",
    # Platform resources
    "platform_setting",
    "platform_registry",
    "platform_registry_repository",
    "platform_registry_version",
    "tier",
    # Managed resources
    "managed_resource",
    "managed_target",
    "managed_rollout",
    "managed_reference_match",
    "managed_package_release",
    "content_pack",
]


class AuditEvent(BaseModel):
    """A privacy-bounded record of an actor acting on a resource.

    ``actor_label``, ``ip_address``, and ``user_agent`` are intentionally
    modeled separately from generic metadata because they contain PII or
    sensitive security context. Stable actor and resource IDs are the primary
    attribution fields.
    """

    organization_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    actor_type: AuditEventActor
    actor_id: uuid.UUID
    actor_label: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    resource_type: AuditResourceType
    resource_id: uuid.UUID | None = None
    action: AuditAction
    status: AuditEventStatus
    data: dict[str, AuditMetadataValue] | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
